import logging
import shutil
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

logger = logging.getLogger(__name__)

LOCAL_ICEBERG_CATALOG_NAME = "local_iceberg"


@dataclass(frozen=True)
class MavenJar:
    """A pinned Maven artifact. All jars below are leaves (no transitive deps), so no resolver is needed."""

    group: str
    artifact: str
    version: str
    sha256: str

    @property
    def coordinate(self) -> str:
        return f"{self.group}:{self.artifact}:{self.version}"

    @property
    def file_name(self) -> str:
        return f"{self.artifact}-{self.version}.jar"

    def repo_path(self) -> str:
        """Standard Maven repository layout, served by Maven Central and every mirror vendor."""
        return f"{self.group.replace('.', '/')}/{self.artifact}/{self.version}/{self.file_name}"


class UnsupportedSparkError(RuntimeError):
    """The installed pyspark is not one of the Spark versions this release supports."""


@dataclass(frozen=True)
class SparkLine:
    """
    One supported Spark minor version ("line") and the Iceberg runtime jar built for it.

    This table is the single source of truth for the support matrix: the pyproject extras, the CI test matrix,
    the Docker image variants, `--version` and the release's compatibility.json are all derived from (or checked
    against) it. See docs/versioning.md.
    """

    spark: str  # Spark minor, e.g. "3.5": the part of the pyspark version that selects the jar
    scala: str  # Scala build of the pyspark wheel for this line (3.5: 2.12, 4.x: 2.13)
    iceberg: str  # iceberg-spark-runtime version; each line may lag behind when Iceberg drops it upstream
    runtime_sha256: str
    pyspark: str  # pyspark specifier of the matching pyproject extra (checked by a test)
    pythons: tuple[str, ...]  # Python versions CI tests this line on, lowest first

    @property
    def extra(self) -> str:
        """pyproject extra that pins pyspark to this line: spark35, spark40, ..."""
        return "spark" + self.spark.replace(".", "")

    @property
    def runtime_jar(self) -> MavenJar:
        return MavenJar(
            group="org.apache.iceberg",
            artifact=f"iceberg-spark-runtime-{self.spark}_{self.scala}",
            version=self.iceberg,
            sha256=self.runtime_sha256,
        )

    @property
    def jars(self) -> tuple[MavenJar, ...]:
        return (self.runtime_jar, SQLITE_JDBC_JAR)

    @property
    def packages(self) -> str:
        """Maven coordinates for spark.jars.packages (Ivy resolution)."""
        return ",".join(j.coordinate for j in self.jars)


# Used by the local JdbcCatalog (SQLite) on every line.
SQLITE_JDBC_JAR = MavenJar(
    group="org.xerial",
    artifact="sqlite-jdbc",
    version="3.55.0.0",
    sha256="e3c658125a6faf6399baa84bb4418c739f4eab8266be9648c0c1a0df97ec2c0f",
)

# Every Spark line that the pinned Iceberg release marks "Maintained" (https://iceberg.apache.org/multi-engine-support/),
# oldest first; the last one is the default (a plain `pip install` and the unsuffixed Docker tags).
# To add a line: an entry here, the matching extra in pyproject.toml, `uv lock`. Bump version and sha256 together:
# the sha256 is `shasum -a 256` of the jar from Maven Central. All runtime jars are leaves (no transitive deps).
SPARK_LINES: tuple[SparkLine, ...] = (
    SparkLine(
        spark="3.5",
        scala="2.12",
        iceberg="1.12.0",
        runtime_sha256="8dd8c90e54ed1a20f2461309d047a255ee56382eb7c0a46162b27a4936fd86dc",
        pyspark=">=3.5.7,<3.6",
        pythons=("3.11",),
    ),
    SparkLine(
        spark="4.0",
        scala="2.13",
        iceberg="1.12.0",
        runtime_sha256="3f50e93e8ed322ae0da0e380f1b6c27116404329c62e55f0586697b1b8378306",
        pyspark=">=4.0.0,<4.1",
        pythons=("3.11", "3.13"),
    ),
    SparkLine(
        spark="4.1",
        scala="2.13",
        iceberg="1.12.0",
        runtime_sha256="3123c3798af642dd537230923548e013ef41cc28b6626e5225808cf5670a0f82",
        pyspark=">=4.1.0,<4.2",
        pythons=("3.11", "3.14"),
    ),
)
DEFAULT_SPARK_LINE: SparkLine = SPARK_LINES[-1]


def installed_pyspark_version() -> str | None:
    """Version of the pyspark this process would import, or None when there is none."""
    try:
        return metadata.version("pyspark")
    except metadata.PackageNotFoundError:
        pass
    try:  # pyspark on PYTHONPATH without dist metadata (e.g. $SPARK_HOME/python)
        import pyspark

        return pyspark.__version__
    except ImportError:
        return None


def spark_minor(version: str) -> str:
    return ".".join(version.split(".")[:2])


def find_spark_line(spark: str) -> SparkLine | None:
    """The line for a Spark minor ("3.5") or full version ("3.5.7")."""
    minor = spark_minor(spark)
    return next((line for line in SPARK_LINES if line.spark == minor), None)


def select_spark_line(pyspark_version: str | None = None) -> SparkLine:
    """The line matching pyspark_version (default: the installed pyspark). Raises for an unsupported version."""
    version = pyspark_version or installed_pyspark_version()
    if version is None:
        raise UnsupportedSparkError("pyspark is not installed. Install iceberg-schema-evolution with its dependencies.")
    line = find_spark_line(version)
    if line is None:
        supported = ", ".join(f"{line.spark} (pyspark{line.pyspark})" for line in SPARK_LINES)
        raise UnsupportedSparkError(
            f"pyspark {version} is not supported by this release. Supported Spark versions: {supported}. "
            "Install a supported pyspark (e.g. `pip install 'iceberg-schema-evolution[spark35]'`), or see "
            "docs/versioning.md for the release that supports your Spark version."
        )
    return line


@dataclass(frozen=True)
class LocalPySparkConfig:
    LINES: tuple[SparkLine, ...] = SPARK_LINES
    # When set, Spark loads the jars from this directory instead of resolving them through Ivy.
    JARS_DIR_ENV: str = "SCHEMA_EVOLUTION_JARS_DIR"


RUN_DIR_PREFIX = "iceberg-schema-evolution-"


@dataclass(frozen=True)
class LocalRunDir:
    """
    The private working directory of one run: the local catalog's SQLite DB and warehouse, Spark's scratch space and
    (with pre-downloaded jars) the Ivy settings dir. It holds the desired state between materialization and the
    PyIceberg read, so no other user may be able to read or replace anything in it.
    """

    root: Path

    @property
    def warehouse(self) -> Path:
        return self.root / "warehouse"

    @property
    def sqlite_db(self) -> Path:
        return self.root / "iceberg_local.db"

    @property
    def spark_local_dir(self) -> Path:
        return self.root / "spark-local"

    @property
    def ivy_dir(self) -> Path:
        return self.root / "ivy"

    @property
    def pyiceberg_uri(self) -> str:
        # SQLAlchemy's pysqlite dialect takes only sqlite3.connect() arguments here: `timeout` (seconds) is its
        # busy timeout. Pragmas such as journal_mode are ignored (SQLAlchemy 2.1 warns); WAL is a property of the
        # database file, which the Spark side (spark_uri) creates and sets first.
        return f"sqlite:///{self.sqlite_db}?timeout=30"

    @property
    def spark_uri(self) -> str:
        return f"jdbc:sqlite:{self.sqlite_db}?journal_mode=WAL&busy_timeout=30000"


@contextmanager
def local_run_dir() -> Generator[LocalRunDir, None, None]:
    """
    Creates the run's directory with tempfile.mkdtemp (a fresh, unpredictable name, mode 0700, owned by this user),
    and removes it on exit, whether the run succeeded or not.
    """
    run_dir = LocalRunDir(Path(tempfile.mkdtemp(prefix=RUN_DIR_PREFIX)))
    try:
        run_dir.warehouse.mkdir()
        logger.debug(f"Local run directory: {run_dir.root}")
        yield run_dir
    finally:
        try:
            shutil.rmtree(run_dir.root)
        except OSError as e:
            logger.warning(f"Could not remove the local run directory {run_dir.root}: {e}")


@dataclass(frozen=True)
class GlobalConfig:
    spark: LocalPySparkConfig = LocalPySparkConfig()


CONFIG = GlobalConfig()
