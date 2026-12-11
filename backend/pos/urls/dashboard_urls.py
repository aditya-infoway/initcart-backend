from django.urls import path
from pos.views.dashboard_views import DashboardSummaryView, ProductStatisticsAPIView, SalesDashboardAPIView
from pos.views.dashboard_v2_views import DashboardV2View

urlpatterns = [
    path("dashboard-summary/", DashboardSummaryView.as_view(), name="dashboard-summary"),
    path("product-stats/", ProductStatisticsAPIView.as_view()),
    path("sales-dashboard/", SalesDashboardAPIView.as_view()),
    path("dashboard-v2/", DashboardV2View.as_view(), name="dashboard-v2"),
]