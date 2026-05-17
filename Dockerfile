# Odoo Tutor
An interactive AI-powered learning tool designed to assist users in mastering Odoo functionalities by assigning practical exercises and providing real-time feedback within an Odoo staging environment.

## Quick Start

1. **Clone the repository:**

    ```sh
    git clone <repository-url>
    cd odoo-tutor-backend
    ```
2. **Create a `.env` file** in the project root with the following variables:

    ```env
    OPENAI_API_KEY=sk-...your-openai-key...
    API_KEY=your_super_secret_key_123
    CHROMA_API_KEY=ck-...your-chroma-key...
    CHROMA_TENANT=your-chroma-tenant
    CHROMA_DATABASE=odoo_tutor
    REDIS_URL=redis://redis:6379
    DATABASE_URL=postgresql://user:password@host:5432/db_name
    CLOUD_SQL_INSTANCE_CONNECTION_NAME=project-id:region:instance-name
    LOG_LEVEL=INFO
    ```

    - `OPENAI_API_KEY`: Your OpenAI API key.
    - `API_KEY`: Required in the `x-api-key` header for all requests.
    - `CHROMA_API_KEY`, `CHROMA_TENANT`, `CHROMA_DATABASE`: Chroma Cloud configuration.
    - `REDIS_URL`: Redis connection URL.
    - `DATABASE_URL`: Postgres connection URL for persistent context labels.
    - `CLOUD_SQL_INSTANCE_CONNECTION_NAME`: Optional Cloud SQL instance name when using the Cloud SQL Auth Proxy.
    - `LOG_LEVEL`: Application log level. Use `INFO` in production and `DEBUG` only for local debugging.

3. **Build and start the services using Docker Compose:**

    ```sh
    docker-compose build --no-cache ms_ai_dev  
    ```

    - Optional: build production container
    ```sh
    docker-compose build --no-cache ms_ai 
    ```
4. Run services
  ```sh
    docker-compose up ms_ai_dev
  ```
5. Run Redis
  ```sh
    docker-compose up -d redis
  ```
  
6. **Service URLs:**
    - AI Service: `http://localhost:8001`
    - Quotation Service: `http://localhost:8000`

## Run  linter and code formatter
 ```sh
    black .  
    isort .
    ruff check --fix .
 ```
 - Run pre-commit (optional)
 ```sh
    pre-commit run --all-files
 ```

 ## Run test
 - Create a virtual enviroment and activate it:
  python -m venv venv
  venv\Scripts\Activate.ps1
 - Run test with coverage
```sh
  pytest tests/ --cov=ms_ai/app --cov-report=html
```
- Run test without coverage
```sh
  pytest --cache-clear tests/ -v
```
- Run locust test for load testing
```sh
  locust -f tests/load/locust_websocket.py --host=http://localhost:8002
```

## Endpoints

### AI Service

- `GET /` — Health check.
- `POST /chat` — Send a message to the AI model and receive a response.
- `GET /validate_exercise` — Validate exercise state.

### Quotation Service

- `GET /` — Health check.
- `POST /generate_quote` — Generate a quotation.

## Example: Chat Endpoint

```sh
curl -X POST http://localhost:8001/chat \
  -H "Content-Type: application/json" \
  -H "x-api-key: $API_KEY" \
  -d '{
    "message": "How do I create a sales quotation in Odoo?",
    "context": {"model": "sale.order"}
  }'
```

**Response:**
```json
{
  "response": "...AI answer...",
  "exercise_id": 1
}
```

## Environment Variables

- All configuration is managed via `.env` and loaded automatically by Docker Compose.
- Restart the service after changing `.env` values.

## Cloud SQL Postgres

For Google Cloud SQL, prefer the Cloud SQL Auth Proxy instead of pointing Docker to `127.0.0.1`.

1. Give the VM service account the Cloud SQL Client role.

2. Configure `.env`:

```env
CLOUD_SQL_INSTANCE_CONNECTION_NAME=project-id:region:instance-name
DATABASE_URL=postgresql://user:password@cloud_sql_proxy:5432/db_name
```

3. Start the app with the Cloud SQL compose overlay:

```sh
docker-compose -f docker-compose.yml -f docker-compose.cloudsql.yml up -d --force-recreate ms_ai
```

4. Verify the app container sees the database URL:

```sh
docker-compose -f docker-compose.yml -f docker-compose.cloudsql.yml exec ms_ai sh -lc 'echo $DATABASE_URL'
```

## Multilingual Support

- The AI model supports multilingual queries (e.g., English, Spanish).
- To add exercises in multiple languages, add fields like `goal_en`, `goal_es` in `content/exercises.json`.

## Error Handling

| HTTP Status | Meaning            | Trigger                                   |
|-------------|--------------------|-------------------------------------------|
| 200         | ✅ OK               | Message sent and response received        |
| 422         | ❌ Validation Error | Missing or invalid "message" field        |
| 500         | 💥 Server Error     | Internal error or OpenAI service failure  |

## Dependencies

### AI Service (`ms_ai`)
- fastapi
- uvicorn
- python-dotenv
- langchain-openai
- langchain-core
- sentence-transformers

### Quotation Service (`ms_pricing`)
- fastapi
- uvicorn
- pandas
- openpyxl

## License
  
This project is licensed under the MIT License.
