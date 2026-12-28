from neo4j import GraphDatabase, Driver, Session
from app.config import settings

_driver: Driver | None = None


def get_driver() -> Driver:
    global _driver
    if _driver is None:
        _driver = GraphDatabase.driver(
            settings.NEO4J_URI,
            auth=(settings.NEO4J_USERNAME, settings.NEO4J_PASSWORD),
            connection_timeout=settings.NEO4J_CONNECTION_TIMEOUT_SECONDS,
        )
    return _driver


def close_driver() -> None:
    """Close and reset the shared Neo4j driver instance."""
    global _driver
    if _driver is not None:
        driver = _driver
        _driver = None
        driver.close()


def get_session() -> Session:
    return get_driver().session()


def init_neo4j_schema():
    """Create uniqueness constraints and indexes on startup."""
    with get_session() as session:
        session.run("CREATE CONSTRAINT repo_url IF NOT EXISTS FOR (r:Repository) REQUIRE r.url IS UNIQUE")
        session.run("CREATE CONSTRAINT file_id IF NOT EXISTS FOR (f:File) REQUIRE (f.repo_url, f.path) IS UNIQUE")
        session.run("CREATE INDEX func_name IF NOT EXISTS FOR (fn:Function) ON (fn.name)")
        session.run("CREATE INDEX class_name IF NOT EXISTS FOR (c:Class) ON (c.name)")
        session.run("CREATE INDEX func_id IF NOT EXISTS FOR (fn:Function) ON (fn.id)")
        session.run("CREATE INDEX class_id IF NOT EXISTS FOR (c:Class) ON (c.id)")
        session.run("CREATE CONSTRAINT task_run_id IF NOT EXISTS FOR (t:TaskRun) REQUIRE t.task_id IS UNIQUE")
        session.run("CREATE INDEX task_run_status IF NOT EXISTS FOR (t:TaskRun) ON (t.status)")
        session.run("CREATE INDEX task_run_repo IF NOT EXISTS FOR (t:TaskRun) ON (t.repository_url)")
        session.run("CREATE INDEX task_run_updated IF NOT EXISTS FOR (t:TaskRun) ON (t.updated_at)")
