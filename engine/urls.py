from django.urls import path
from . import views

urlpatterns = [
    path('health/', views.HealthCheckView.as_view(), name='health_check'),

    path('workflows/', views.WorkflowView.as_view(), name='workflows'),

    path('workflows/<int:id>/', views.WorkflowView.as_view(), name='workflow'),

    path(
        'workflows/<int:workflow_id>/run/',
        views.CreateRunView.as_view(),
        name='create-run'
    ),

    path('runs/', views.RunListView.as_view(), name='runs'),

    path('runs/<int:id>/cancel/', views.CancelRunView.as_view(), name='cancel-run'),

    path('runs/<int:id>/', views.RunDetailView.as_view(), name='run'),
]