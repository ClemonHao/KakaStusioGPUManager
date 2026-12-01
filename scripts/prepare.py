"""Create local development configuration and credentials without overwriting secrets."""
from pathlib import Path
import secrets

root = Path(__file__).resolve().parents[1]
directory = root / ".runtime" / "secrets"
directory.mkdir(parents=True, exist_ok=True, mode=0o700)
directory.chmod(0o700)


def secret(name, value=None):
    path = directory / name
    if not path.exists():
        with path.open("x", encoding="utf-8") as stream:
            stream.write((value or secrets.token_hex(32)) + "\n")
        # Compose file-based secrets retain file modes on Linux. The containing host
        # directory is 0700; mounted individual files are readable by the app UID.
        path.chmod(0o644)
    return path.read_text().strip()


postgres_password = secret("postgres_password")
rabbit_password = secret("rabbit_password")
secret("database_url", f"postgresql+psycopg://executor:{postgres_password}@postgres:5432/executor")
secret("broker_url", f"amqp://executor:{rabbit_password}@rabbitmq:5672//")
secret("api_token")
secret("gpu_agent_token")
config = root / "config" / "local.yaml"
if not config.exists():
    config.write_text("""database_url: sqlite:///.runtime/executor.db
storage_root: .runtime/files
backend: mock
mock_api_enabled: true
poll_seconds: 0.1
clients:
  - id: kaka-studio
    token_file: .runtime/secrets/api_token
""", encoding="utf-8")
print("Prepared config/local.yaml and .runtime/secrets (existing credentials preserved).")
