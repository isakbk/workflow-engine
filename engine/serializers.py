
from rest_framework import serializers
from engine.models import Workflow, Run, TaskRun, Attempt
from engine.definition import validate_definition, build_graph, find_cycle,validate_executors



class WorkflowSerializer(serializers.ModelSerializer):

    class Meta:
        model = Workflow
        fields = [
            'id',
            'name',
            'definition',
            'cron',
            'is_active',
            'version',
            'created_at'
        ]
        read_only_fields = ['id', 'created_at', 'version']

    def validate(self, attrs):
        # Definition request मा पठाइएको छैन भने validation skip गर्ने
        if 'definition' not in attrs:
            return attrs

        definition = attrs['definition']

        # Step 1: Shape validation
        errors = validate_definition(definition)
        execuation_error=validate_executors(definition)
        errors.extend(execuation_error)

        if errors:
            raise serializers.ValidationError({
                'definition': errors
            })

        # Step 2: Build graph only after shape validation
        graph = build_graph(definition)

        # Step 3: Cycle validation
        cycle = find_cycle(graph)

        if cycle:
            path = " -> ".join(cycle)

            raise serializers.ValidationError({
                'definition': [
                    f"Cycle detected: {path}"
                ]
            })

        return attrs

    def create(self, validated_data):
        # Every new workflow starts at version 1
        validated_data['version'] = 1

        return super().create(validated_data)

    def update(self, instance, validated_data):
        # Definition पठाइएको छ कि छैन?
        if 'definition' in validated_data:

            old_definition = instance.definition or {}
            new_definition = validated_data['definition']

            old_tasks = old_definition.get('tasks', [])

            # पुरानो definition मा task छ र definition फरक छ भने
            if old_tasks and old_definition != new_definition:
                instance.version += 1

        return super().update(instance, validated_data)


class AttemptSerializer(serializers.ModelSerializer):
    class Meta:
        model = Attempt
        fields = [
            'number',
            'status',
            'worker_id',
            'started_at',
            'finished_at',
            'error'
        ]


class TaskRunSerializer(serializers.ModelSerializer):
    attempts = AttemptSerializer(many=True, read_only=True)
    
    class Meta:
        model = TaskRun
        fields = [
            'id',
            'name',
            'fn',
            'depends_on',
            'status',
            'attempt',
            'max_attempts',
            'timeout_seconds',
            'error',
            'output',
            'started_at',
            'finished_at',
            'attempts'
        ]
    
    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Order attempts by number
        data['attempts'] = sorted(data['attempts'], key=lambda x: x['number'])
        return data


class RunListSerializer(serializers.ModelSerializer):
    workflow_name = serializers.CharField(source='workflow.name', read_only=True)
    
    class Meta:
        model = Run
        fields = [
            'id',
            'workflow',
            'workflow_name',
            'status',
            'trigger',
            'created_at',
            'started_at',
            'finished_at'
        ]


class RunDetailSerializer(serializers.ModelSerializer):
    workflow_name = serializers.CharField(source='workflow.name', read_only=True)
    task_runs = TaskRunSerializer(many=True, read_only=True)
    
    class Meta:
        model = Run
        fields = [
            'id',
            'workflow',
            'workflow_name',
            'status',
            'trigger',
            'created_at',
            'started_at',
            'finished_at',
            'task_runs'
        ]
