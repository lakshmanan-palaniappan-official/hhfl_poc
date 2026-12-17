
"""USGS Datalab SDP pipeline entry point.

The domain configuration defines the Bronze, Silver and Gold datasets.
Transformation functions and DQX rules are registered through the
USGS domain's imported Python modules.

The Datalab framework generates the Lakeflow SDP graph from config/usgs.
"""

from pyspark.sql import SparkSession

from datalab.config import pipeline_conf
from datalab.framework import generate


# Use the active SDP runtime session on Databricks.
# Fall back to creating a Spark session for local execution.
spark = SparkSession.getActiveSession() or SparkSession.builder.getOrCreate()

# Load and generate the complete USGS medallion pipeline.
generate(
    spark,
    pipeline_conf(spark, "datalab.config_dir"),
)
