from datetime import datetime
from airflow import DAG
from airflow.providers.docker.operators.docker import DockerOperator

DOCKER_IMAGE_NAME = "ghcr.io/thebluetonguegiraffe/the_news_hub:latest"


default_args = {
    "owner": "the_blue_tongue_giraffe_dev",
    "depends_on_past": False,
    "email": ["thebluetonguegiraffe@gmail.com"],
    "email_on_failure": True,
    "email_on_retry": False,
}

dag = DAG(
    "ingest_scrapper_news_dag",
    default_args=default_args,
    description="DAG for API news ingestion",
    schedule="55 11,23 * * *",  # Run every day at 23:55
    start_date=datetime(2025, 8, 1),
    catchup=False,
    tags=["ingestion", "news", "scrapper"],
)


ingest_news_scrapper = DockerOperator(
    task_id="ingest_scrapper_news",
    image=DOCKER_IMAGE_NAME,
    auto_remove=True,
    command="""
    sh -c "
    echo 'RUNNING: python scripts/db_population/ingest_scrapper_news.py' -d {{ data_interval_end.strftime('%Y-%m-%dT%H:%M:%S') }}  
    python scripts/db_population/ingest_scrapper_news.py -d {{ data_interval_end.strftime('%Y-%m-%dT%H:%M:%S') }}
    "
    """,  # noqa
    environment={
        "PYTHONPATH": "/the_news_hub",
        "QDRANT_URL": "{{ var.value.QDRANT_URL }}",
        "QDRANT_API_KEY": "{{ var.value.QDRANT_API_KEY }}",
        "FINLIGHT_API_TOKEN": "{{ var.value.FINLIGHT_API_TOKEN }}",
        "VOYAGE_API_KEY": "{{ var.value.VOYAGE_API_KEY }}",
    },
    network_mode="bridge",
    docker_url="unix://var/run/docker.sock",
    dag=dag,
    docker_conn_id="ghcr_test",
    force_pull=True,
    # output in the mail
    do_xcom_push=True,
    xcom_all=True,
)
