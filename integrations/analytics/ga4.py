import os
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import DateRange, Dimension, Metric, RunReportRequest
from google.oauth2 import service_account

from analytics.models import AnalyticsData


def resolve_google_credentials_path() -> str:
    raw_path = (
        getattr(settings, "GOOGLE_APPLICATION_CREDENTIALS", "")
        or os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")
    ).strip()
    if not raw_path:
        raise ImproperlyConfigured(
            "GOOGLE_APPLICATION_CREDENTIALS must be set to the mounted service account JSON path."
        )
    path = Path(raw_path)
    if not path.is_file():
        raise ImproperlyConfigured(
            f"GOOGLE_APPLICATION_CREDENTIALS does not point to an existing file: {raw_path}"
        )
    return str(path)


class GA4AnalyticsFetcher:
    def fetch_and_store(self) -> None:
        property_id = str(getattr(settings, "GOOGLE_ANALYTICS_PROPERTY_ID", "") or "").strip()
        if not property_id:
            raise ImproperlyConfigured("GOOGLE_ANALYTICS_PROPERTY_ID must be set when ANALYTICS_PROVIDER=ga4.")
        credentials = service_account.Credentials.from_service_account_file(
            resolve_google_credentials_path()
        )
        client = BetaAnalyticsDataClient(credentials=credentials)

        request = RunReportRequest(
            property=f"properties/{property_id}",
            dimensions=[Dimension(name="date")],
            metrics=[
                Metric(name="screenPageViews"),
                Metric(name="activeUsers"),
                Metric(name="newUsers"),
                Metric(name="sessions"),
                Metric(name="averageSessionDuration"),
                Metric(name="bounceRate"),
            ],
            date_ranges=[DateRange(start_date="7daysAgo", end_date="today")],
        )

        response = client.run_report(request)

        for row in response.rows:
            date_str = row.dimension_values[0].value
            AnalyticsData.objects.update_or_create(
                date=date_str,
                defaults={
                    "page_views": int(row.metric_values[0].value),
                    "active_users": int(row.metric_values[1].value),
                    "new_users": int(row.metric_values[2].value),
                    "sessions": int(row.metric_values[3].value),
                    "avg_session_duration": float(row.metric_values[4].value),
                    "bounce_rate": float(row.metric_values[5].value),
                },
            )
