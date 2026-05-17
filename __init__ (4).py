services:
  cloud_sql_proxy:
    image: gcr.io/cloud-sql-connectors/cloud-sql-proxy:2
    command:
      - "--address=0.0.0.0"
      - "--port=5432"
      - "${CLOUD_SQL_INSTANCE_CONNECTION_NAME}"
    networks:
      - my_network
    restart: unless-stopped

  ms_ai:
    depends_on:
      - redis
      - cloud_sql_proxy

  ms_ai_dev:
    depends_on:
      - redis
      - cloud_sql_proxy
