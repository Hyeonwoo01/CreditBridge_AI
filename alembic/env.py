from logging.config import fileConfig

from sqlalchemy import create_engine

import backend.models  # noqa: F401  (모델 등록)
from alembic import context
from backend.config import get_settings
from backend.db.base import Base

config = context.config
if config.config_file_name is not None:
    # 기본값은 이미 만들어진 로그를 모두 끈다. 테스트처럼 앱과 같은 프로세스에서 돌려도 앱 로그가 남게 한다
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(url=get_settings().database_url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = config.attributes.get("database_url") or get_settings().database_url
    engine = create_engine(url)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
