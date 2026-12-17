
"""USGS earthquake transformations for the Datalab medallion pipeline."""

from __future__ import annotations

from pyspark.sql import DataFrame
from pyspark.sql import functions as F

from datalab.framework.registry import transform


@transform("usgs.flatten_geojson_features")
def flatten_geojson_features(df: DataFrame) -> DataFrame:
    """Flatten Bronze GeoJSON FeatureCollections into individual events.

    Expected Bronze columns:
        features: array of GeoJSON Feature structs
        _ingest_ts: Datalab ingestion timestamp
        _source_file: source file path

    Deleted events are retained for downstream Silver CDC processing.
    """

    expanded = df.select(
        F.explode_outer("features").alias("feature"),
        F.col("_ingest_ts"),
        F.col("_source_file"),
    ).filter(F.col("feature").isNotNull())

    properties = F.col("feature.properties")
    coordinates = F.col("feature.geometry.coordinates")

    status = F.lower(
        F.trim(
            F.coalesce(
                properties.getField("status").cast("string"),
                F.lit(""),
            )
        )
    )

    is_deleted = status == F.lit("deleted")

    event_time_ms = properties.getField("time").cast("long")
    updated_time_ms = properties.getField("updated").cast("long")

    event_time = F.when(
        event_time_ms.isNotNull(),
        F.timestamp_millis(event_time_ms),
    )

    updated_at = F.coalesce(
        F.when(
            updated_time_ms.isNotNull(),
            F.timestamp_millis(updated_time_ms),
        ),
        event_time,
        F.col("_ingest_ts").cast("timestamp"),
    )

    return expanded.select(
        F.col("feature.id").cast("string").alias("event_id"),

        event_time.alias("event_time"),
        updated_at.alias("updated_at"),

        properties.getField("mag").cast("double").alias("magnitude"),
        properties.getField("place").cast("string").alias("place"),
        properties.getField("status").cast("string").alias("status"),
        properties.getField("type").cast("string").alias("event_type"),

        properties.getField("alert").cast("string").alias("alert"),
        properties.getField("sig").cast("integer").alias("significance"),
        properties.getField("tsunami").cast("integer").alias("tsunami"),
        properties.getField("felt").cast("integer").alias("felt"),

        properties.getField("cdi").cast("double").alias("cdi"),
        properties.getField("mmi").cast("double").alias("mmi"),
        properties.getField("nst").cast("integer").alias("station_count"),
        properties.getField("dmin").cast("double").alias("minimum_distance"),
        properties.getField("rms").cast("double").alias("rms"),
        properties.getField("gap").cast("double").alias("gap"),

        properties.getField("magType")
        .cast("string")
        .alias("magnitude_type"),

        properties.getField("net").cast("string").alias("network"),
        properties.getField("code").cast("string").alias("network_event_code"),
        properties.getField("url").cast("string").alias("event_url"),

        F.element_at(coordinates, 1)
        .cast("double")
        .alias("longitude"),

        F.element_at(coordinates, 2)
        .cast("double")
        .alias("latitude"),

        F.element_at(coordinates, 3)
        .cast("double")
        .alias("depth_km"),

        is_deleted.alias("is_deleted"),

        F.col("_ingest_ts").cast("timestamp").alias("ingest_timestamp"),
        F.col("_source_file").cast("string").alias("source_file"),

        F.current_timestamp().alias("processed_at"),
    )


@transform("usgs.daily_earthquake_analytics")
def daily_earthquake_analytics(df: DataFrame) -> DataFrame:
    """Generate daily analytics from the current Silver earthquake state."""

    active_events = df.filter(
        (F.col("is_deleted") == F.lit(False))
        & F.col("event_time").isNotNull()
    )

    return (
        active_events
        .withColumn("event_date", F.to_date("event_time"))
        .groupBy("event_date")
        .agg(
            F.countDistinct("event_id").alias("total_earthquakes"),

            F.round(
                F.avg("magnitude"), 2
            ).alias("average_magnitude"),

            F.round(
                F.max("magnitude"), 2
            ).alias("maximum_magnitude"),

            F.round(
                F.min("magnitude"), 2
            ).alias("minimum_magnitude"),

            F.round(
                F.avg("depth_km"), 2
            ).alias("average_depth_km"),

            F.sum(
                F.when(F.col("significance") >= 600, 1).otherwise(0)
            ).alias("significant_earthquakes"),

            F.sum(
                F.when(F.col("significance") >= 1000, 1).otherwise(0)
            ).alias("major_earthquakes"),

            F.sum(
                F.when(F.col("tsunami") > 0, 1).otherwise(0)
            ).alias("tsunami_events"),
        )
        .withColumn("processed_at", F.current_timestamp())
    )
