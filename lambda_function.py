import os
import math
import json
import logging
from datetime import datetime, timedelta
import random
import cfgrib
import xarray as xr
import pandas as pd
import pytz
import pg8000
import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError
import requests
import time
from ecmwf.opendata import Client

# Configure logging
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Add console handler for local testing
if not logger.handlers:
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

# Database configuration
DB_HOST = os.environ.get("DB_HOST")
DB_USER = os.environ.get("DB_USER")
DB_PASSWORD = os.environ.get("DB_PASSWORD")
DB_NAME = os.environ.get("DB_NAME")

# API credentials
SYNOPTIC_API_TOKEN = os.environ.get("SYNOPTIC_API_TOKEN")

# S3 configuration
S3_BUCKET_NAME = "kuti-forecast-data"
S3_CACHE_PREFIX = os.environ.get("S3_CACHE_PREFIX", "ecmwf-cache")

# ECMWF data download strategy:
# - Always tries ecmwf.opendata client first (downloads only 'tp' parameter, ~99% bandwidth reduction)
# - The client tries each mirror in ECMWF_CLIENT_SOURCES in order until one succeeds
# - Automatically falls back to direct S3 downloads if client fails
# - Both historical and forecast data use this approach
ECMWF_CLIENT_SOURCES = [
    source.strip()
    for source in os.environ.get("ECMWF_CLIENT_SOURCES", "google,aws").split(",")
    if source.strip()
]

# By default the ecmwf.opendata client retries busy (503) responses up to 500 times,
# 120 seconds apart, which can run past the Lambda timeout. Retry only a few times with
# a short backoff instead so a busy mirror fails quickly and the next mirror is tried.
ECMWF_CLIENT_MAX_TRIES = int(os.environ.get("ECMWF_CLIENT_MAX_TRIES", 3))
ECMWF_CLIENT_RETRY_AFTER = (5, 20, 2)  # seconds: wait 5, then double each retry up to 20

ANTECEDENT_PERIOD = int(os.environ.get("ANTECEDENT_PERIOD", 24))  # hours

# Forecast covers through the end of this many Alaska calendar days, starting today
FORECAST_DAYS = 3

# Gauge data freshness limits. The latest observation must be no older than
# GAUGE_MAX_AGE_MINUTES, and the antecedent timeseries must not have any gaps
# (including at the start or end of the period) longer than GAUGE_MAX_GAP_MINUTES.
GAUGE_MAX_AGE_MINUTES = int(os.environ.get("GAUGE_MAX_AGE_MINUTES", 120))
GAUGE_MAX_GAP_MINUTES = int(os.environ.get("GAUGE_MAX_GAP_MINUTES", 120))

# A place that already has a row inserted within this many minutes is skipped, so
# a retry or rerun only fills in the places that failed
RECENT_RUN_MINUTES = int(os.environ.get("RECENT_RUN_MINUTES", 60))

# Location coordinates (lat, lon) for nearest grid cell lookup
LOCATIONS = {
    "Craig": {
        "lat": 55.48,
        "lon": -133.15,
        "gauge_id": "CRGA2",
        "var": "precip_accum_one_hour",
    },
    "Kasaan": {
        "lat": 55.54,
        "lon": -132.40,
        "gauge_id": "PWKA2",
        "var": "precip_interval",
    },
}

alaska_tz = pytz.timezone("US/Alaska")

s3_client = boto3.client("s3") if S3_BUCKET_NAME else None
ecmwf_s3_client = boto3.client(
    "s3", region_name="eu-central-1", config=Config(signature_version=UNSIGNED)
)
ecmwf_bucket = "ecmwf-forecasts"


def retrieve_with_ecmwf_client(target, **request):
    """
    Retrieve ECMWF Open Data with the ecmwf.opendata client, trying each mirror in
    ECMWF_CLIENT_SOURCES in order. Raises the last error if every mirror fails.
    """
    last_error = None
    for source in ECMWF_CLIENT_SOURCES:
        try:
            logger.info(f"Retrieving ECMWF data from {source} mirror")
            client = Client(
                source=source,
                model="ifs",
                resol="0p25",
                maximum_retries=ECMWF_CLIENT_MAX_TRIES,
                retry_after=ECMWF_CLIENT_RETRY_AFTER,
                # Ignore the server's Retry-After header, which could request a wait
                # longer than the Lambda timeout
                use_server_retry_after=False,
            )
            client.retrieve(target=target, **request)
            return
        except Exception as e:
            logger.warning(f"ECMWF client failed using {source} mirror: {e}")
            last_error = e

    raise last_error


def landslide_threshold(antecedent_mm: float) -> float:
    m = 14
    b = -0.05

    # If antecedent is zero or negative, return the base threshold value
    if antecedent_mm <= 0.0:
        return m

    # y = m * x ** b
    return m * antecedent_mm**b


def landslide_risk(rainfall_mm: float, threshold_upper: float) -> int:
    threshold_lower = threshold_upper / 2
    if rainfall_mm < threshold_lower:
        return 0
    elif rainfall_mm < threshold_upper:
        return 1
    elif rainfall_mm >= threshold_upper:
        return 2


def get_gauge_precipitation(place_name: str):
    """
    Retrieve real-time precipitation data from Synoptic API for the given location.
    Returns dict with intensity and antecedent values, or None if data unavailable.
    """
    if not SYNOPTIC_API_TOKEN:
        logger.warning(
            f"SYNOPTIC_API_TOKEN not configured, skipping gauge data for {place_name}"
        )
        return None

    location_info = LOCATIONS.get(place_name)
    gauge_id = location_info["gauge_id"]

    try:
        # Get current precipitation
        latest_url = "https://api.synopticdata.com/v2/stations/latest"
        latest_params = {
            "token": SYNOPTIC_API_TOKEN,
            "stid": gauge_id,
            "vars": location_info["var"],
            # Only return observations within the max age so an offline gauge
            # doesn't return an old value as the latest observation
            "within": str(GAUGE_MAX_AGE_MINUTES),
        }

        logger.info(f"Fetching current precipitation for {gauge_id}...")
        latest_response = requests.get(latest_url, params=latest_params, timeout=30)
        latest_response.raise_for_status()
        latest_data = latest_response.json()

        # Synoptic returns no stations when the gauge has no observation within
        # the "within" window (e.g., the gauge is offline or reporting late)
        if not latest_data.get("STATION"):
            summary = latest_data.get("SUMMARY", {})
            logger.error(
                f"No recent observation for {gauge_id} within {GAUGE_MAX_AGE_MINUTES} "
                f"minutes (Synoptic: {summary.get('RESPONSE_MESSAGE', 'no message')})"
            )
            return None

        # Extract current precipitation
        latest_ob = latest_data["STATION"][0]["OBSERVATIONS"][
            f"{location_info['var']}_value_1"
        ]
        current_precip = latest_ob["value"]
        current_precip_time = datetime.fromisoformat(latest_ob["date_time"])
        logger.info(
            f"Current precipitation for {gauge_id}: {current_precip} mm at {current_precip_time.isoformat()}"
        )

        now_utc = datetime.now(pytz.utc)

        # Double check the observation age in case the API ignores the "within" filter
        current_precip_age = now_utc - current_precip_time
        if current_precip_age > timedelta(minutes=GAUGE_MAX_AGE_MINUTES):
            logger.error(
                f"Latest observation for {gauge_id} is stale: {current_precip_time.isoformat()} "
                f"is older than {GAUGE_MAX_AGE_MINUTES} minutes"
            )
            return None

        if current_precip is None:
            logger.error(f"Latest observation for {gauge_id} has no value")
            return None

        antecedent_minutes = ANTECEDENT_PERIOD * 60

        # Fetch ANTECEDENT_PERIOD hours of accumulated precipitation
        timeseries_url = "https://api.synopticdata.com/v2/stations/timeseries"
        timeseries_params = {
            "token": SYNOPTIC_API_TOKEN,
            "stid": gauge_id,
            "recent": str(antecedent_minutes),
            "precip": "1",
        }

        logger.info(
            f"Fetching {ANTECEDENT_PERIOD}-hour precipitation for {gauge_id}..."
        )
        timeseries_response = requests.get(
            timeseries_url, params=timeseries_params, timeout=30
        )
        timeseries_response.raise_for_status()
        timeseries_data = timeseries_response.json()

        if not timeseries_data.get("STATION"):
            summary = timeseries_data.get("SUMMARY", {})
            logger.error(
                f"No antecedent observations returned for {gauge_id} "
                f"(Synoptic: {summary.get('RESPONSE_MESSAGE', 'no message')})"
            )
            return None

        timeseries_obs = timeseries_data["STATION"][0]["OBSERVATIONS"]

        # Make sure the observations cover the full antecedent period without large
        # gaps, otherwise the accumulated precipitation will be underestimated
        ob_times = [datetime.fromisoformat(ts) for ts in timeseries_obs["date_time"]]
        if not ob_times:
            logger.error(f"No antecedent observations returned for {gauge_id}")
            return None

        period_start = now_utc - timedelta(hours=ANTECEDENT_PERIOD)
        coverage_points = [period_start] + ob_times + [now_utc]
        max_gap = max(
            later - earlier
            for earlier, later in zip(coverage_points, coverage_points[1:])
        )
        if max_gap > timedelta(minutes=GAUGE_MAX_GAP_MINUTES):
            logger.error(
                f"Antecedent observations for {gauge_id} have a gap of {max_gap} "
                f"(max allowed {GAUGE_MAX_GAP_MINUTES} minutes) between "
                f"{period_start.isoformat()} and {now_utc.isoformat()}"
            )
            return None

        # Extract ANTECEDENT_PERIOD hours of accumulated precipitation
        antecedent_precip = timeseries_obs["precip_accumulated_set_1d"][-1]

        if antecedent_precip is None:
            logger.error(f"Accumulated antecedent precipitation for {gauge_id} has no value")
            return None

        logger.info(
            f"{ANTECEDENT_PERIOD}-hour accumulated precipitation for {gauge_id}: {antecedent_precip} mm"
        )

        return {
            "current_precip_mm": current_precip,
            "antecedent_precip_mm": antecedent_precip,
        }

    except requests.exceptions.RequestException as e:
        logger.error(f"Error fetching Synoptic data for {gauge_id}: {e}")
        return None
    except (KeyError, IndexError, TypeError) as e:
        logger.error(f"Error parsing Synoptic data for {gauge_id}: {e}")
        return None
    except Exception as e:
        logger.exception(f"Unexpected error processing Synoptic data for {gauge_id}")
        return None


def get_historical_ecmwf_precipitation_with_s3(forecast_time):
    """
    Retrieve historical ECMWF forecast precipitation from public S3 bucket.
    Downloads archived forecast data to cover the time range [historical_start_time, forecast_time).
    Data is available in 3 hour intervals starting at the 00 or 12 initialization of the model.
    Returns dict with Craig and Kasaan's data or None if unavailable.
    """
    historical_start_time = forecast_time - timedelta(hours=ANTECEDENT_PERIOD)

    try:
        logger.info(
            f"Downloading historical ECMWF data from S3: {historical_start_time.strftime('%Y-%m-%d %HZ')} to {forecast_time.strftime('%Y-%m-%d %HZ')}"
        )

        # We choose a historical initialization time earlier than the historical start time
        # so that we have forecast data that cover that period.
        init_time = historical_start_time.replace(minute=0, second=0, microsecond=0)
        if init_time.hour == 12:
            init_time = historical_start_time.replace(
                hour=0
            )  # Use midnight of same day
        else:
            # If historical_start_time is before noon, go back to previous day's noon forecast output
            init_time = (historical_start_time - timedelta(days=1)).replace(hour=12)

        logger.info(
            f"Using forecast initialized at {init_time.strftime('%Y-%m-%d %HZ')} for historical data"
        )

        # ECMWF S3 bucket structure: s3://ecmwf-forecasts/{date}/{time}z/ifs/0p25/oper/
        date_str = init_time.strftime("%Y%m%d")
        time_str = f"{init_time.hour:02d}z"
        base_path = f"{date_str}/{time_str}/ifs/0p25/oper"

        historical_data = {}
        # Not hard coded to allow for future additions of locations
        for place_name in LOCATIONS.keys():
            historical_data[place_name] = []

        # This is the precipitation accumulated up to the previous timestep
        running_precip_m = {place_name: 0.0 for place_name in LOCATIONS.keys()}

        # Generate timesteps at 3 hour intervals, which matches the ECMWF output frequency.
        # Precipitation is accumulated from init_time, so the step at historical_start_time
        # is downloaded only to seed the running total and is not added to the output.
        current_time = historical_start_time
        while current_time <= forecast_time:
            hours_from_init = int((current_time - init_time).total_seconds() / 3600)
            is_seed_step = current_time == historical_start_time

            # Download this specific timestep
            grib_file = f"/tmp/ecmwf_hist_{init_time.strftime('%Y%m%d%H')}_{hours_from_init}h.grib2"
            s3_key = f"{base_path}/{date_str}{init_time.hour:02d}0000-{hours_from_init}h-oper-fc.grib2"

            logger.info(
                f"Downloading historical step {hours_from_init}h from s3://{ecmwf_bucket}/{s3_key}"
            )

            max_retries = 5
            base_retry_delay = 3  # Increased from 2

            # Sometimes the S3 bucket returns SlowDown errors which require
            # retrying the download so that we don't miss a step.
            for attempt in range(max_retries):
                try:
                    ecmwf_s3_client.download_file(ecmwf_bucket, s3_key, grib_file)

                    # Open GRIB file and grab the total precipitation variable
                    ds = xr.open_dataset(
                        grib_file,
                        engine="cfgrib",
                        backend_kwargs={"filter_by_keys": {"shortName": "tp"}},
                    )

                    for place_name, location_info in LOCATIONS.items():
                        lat = location_info["lat"]
                        lon = location_info["lon"]

                        # Pull the closest data location for this timestep
                        precip_values = ds["tp"].sel(
                            latitude=lat, longitude=lon, method="nearest"
                        )

                        # Total precipitation is returned in meters
                        precip_m = float(precip_values.values)

                        if is_seed_step:
                            running_precip_m[place_name] = precip_m
                            continue

                        # Subtract running precipitation to get incremental precipitation.
                        # Convert to millimeters divided by 3 hour period to get intensity mm/hr
                        precip_mm = (
                            (precip_m - running_precip_m[place_name]) * 1000
                        ) / 3

                        if precip_mm < 0:
                            logger.warning(
                                f"Negative historical precipitation detected for {place_name} at {current_time}: "
                                f"precip_mm={precip_mm:.4f}, precip_m={precip_m:.6f}, running={running_precip_m[place_name]:.6f}. "
                                f"Setting to 0.0"
                            )
                            precip_mm = 0.0

                        # Set running total precipitation for next iteration
                        running_precip_m[place_name] = precip_m

                        # Calculate timestamp in Alaska timezone
                        ts_alaska = current_time.astimezone(alaska_tz)

                        historical_data[place_name].append(
                            {"timestamp": ts_alaska.isoformat(), "precip_mm": precip_mm}
                        )

                    ds.close()

                    # Remove the GRIB file after being processed
                    if os.path.exists(grib_file):
                        os.remove(grib_file)

                    # Add a small delay between successful downloads to avoid rate limiting
                    time.sleep(0.5 + random.uniform(0, 0.5))  # 0.5-1.0 second delay

                    # Break out of loop if we're successful
                    break

                except ClientError as e:
                    error_code = e.response.get("Error", {}).get("Code", "")
                    if attempt < max_retries - 1:
                        # Check if it's a SlowDown or rate limit error
                        if error_code in ["SlowDown", "ServiceUnavailable", "503"]:
                            # Exponential backoff with jitter
                            retry_delay = base_retry_delay * (2**attempt)
                            jitter = random.uniform(
                                0, retry_delay * 0.3
                            )  # Add up to 30% jitter
                            total_delay = retry_delay + jitter
                            logger.warning(
                                f"SlowDown error on historical step {hours_from_init}h (attempt {attempt + 1}/{max_retries}), "
                                f"retrying in {total_delay:.1f}s..."
                            )
                            time.sleep(total_delay)
                        else:
                            logger.error(
                                f"Error downloading historical step {hours_from_init}h: {e}"
                            )
                            # If we can't get a timestep, abort
                            return None
                    else:
                        logger.error(
                            f"Failed to download historical step {hours_from_init}h after {max_retries} attempts: {e}"
                        )
                        # Clean up partial file if it exists
                        if os.path.exists(grib_file):
                            os.remove(grib_file)
                        # If we can't get a timestep, abort
                        return None
                except Exception as e:
                    error_str = str(e)
                    if attempt < max_retries - 1:
                        # Check if it's a SlowDown error in the error string
                        if "SlowDown" in error_str or "503" in error_str:
                            # Exponential backoff with jitter
                            retry_delay = base_retry_delay * (2**attempt)
                            jitter = random.uniform(0, retry_delay * 0.3)
                            total_delay = retry_delay + jitter
                            logger.warning(
                                f"SlowDown error on historical step {hours_from_init}h (attempt {attempt + 1}/{max_retries}), "
                                f"retrying in {total_delay:.1f}s..."
                            )
                            time.sleep(total_delay)
                        else:
                            logger.error(
                                f"Error processing historical step {hours_from_init}h: {e}"
                            )
                            # If we can't get a timestep, abort
                            return None
                    else:
                        logger.error(
                            f"Failed to download historical step {hours_from_init}h after {max_retries} attempts: {e}"
                        )
                        # Clean up partial file if it exists
                        if os.path.exists(grib_file):
                            os.remove(grib_file)
                        # If we can't get a timestep, abort
                        return None

            current_time += timedelta(hours=3)

        if historical_data and any(historical_data.values()):
            return historical_data
        else:
            logger.error("No historical data retrieved")
            return None

    except Exception as e:
        logger.exception(f"Error retrieving historical ECMWF data from S3: {e}")
        return None


def get_historical_ecmwf_precipitation_with_client(forecast_time):
    """
    Retrieve historical ECMWF forecast precipitation using the ecmwf-opendata client.
    Downloads archived forecast data to cover the time range [historical_start_time, forecast_time).
    Filters to only 'tp' parameter for ~99% bandwidth reduction vs direct S3 downloads.
    
    Returns dict with Craig and Kasaan's data or None if unavailable.
    """
    historical_start_time = forecast_time - timedelta(hours=ANTECEDENT_PERIOD)

    try:
        logger.info(
            f"Downloading historical ECMWF data: {historical_start_time.strftime('%Y-%m-%d %HZ')} to {forecast_time.strftime('%Y-%m-%d %HZ')}"
        )

        # We choose a historical initialization time earlier than the historical start time
        # so that we have forecast data that cover that period.
        init_time = historical_start_time.replace(minute=0, second=0, microsecond=0)
        if init_time.hour == 12:
            init_time = historical_start_time.replace(
                hour=0
            )  # Use midnight of same day
        else:
            # If historical_start_time is before noon, go back to previous day's noon forecast output
            init_time = (historical_start_time - timedelta(days=1)).replace(hour=12)

        logger.info(
            f"Using forecast initialized at {init_time.strftime('%Y-%m-%d %HZ')} for historical data"
        )

        # Calculate which forecast steps we need
        current_time = historical_start_time + timedelta(hours=3)
        steps = []
        while current_time <= forecast_time:
            hours_from_init = int((current_time - init_time).total_seconds() / 3600)
            steps.append(hours_from_init)
            current_time += timedelta(hours=3)

        # Precipitation is accumulated from init_time, so the step at historical_start_time
        # is also downloaded to seed the running total. It is not added to the output.
        seed_step = int((historical_start_time - init_time).total_seconds() / 3600)

        logger.info(f"Requesting historical steps: {[seed_step] + steps}")

        date_str = init_time.strftime("%Y%m%d")
        time_hour = init_time.hour
        
        # Download to temporary file
        temp_file = f"/tmp/ecmwf_hist_{date_str}{time_hour:02d}.grib2"
        
        # Retrieve all historical timesteps in one batch
        retrieve_with_ecmwf_client(
            date=int(date_str),
            time=time_hour,
            stream="oper",
            type="fc",
            step=[seed_step] + steps,
            param=["tp"],  # Only total precipitation
            target=temp_file,
        )

        logger.info(f"Downloaded historical to {temp_file}, size: {os.path.getsize(temp_file) / 1024 / 1024:.2f} MB")
        
        # Parse the GRIB file
        historical_data = {}
        for place_name in LOCATIONS.keys():
            historical_data[place_name] = []
        
        # Open all timesteps at once
        ds = xr.open_dataset(
            temp_file,
            engine="cfgrib",
            backend_kwargs={"filter_by_keys": {"shortName": "tp"}},
        )

        # Seed the running total with the precipitation accumulated up to historical_start_time
        seed_data = ds.sel(step=pd.Timedelta(hours=seed_step))
        running_precip_m = {
            place_name: float(
                seed_data["tp"].sel(
                    latitude=location_info["lat"],
                    longitude=location_info["lon"],
                    method="nearest",
                ).values
            )
            for place_name, location_info in LOCATIONS.items()
        }

        # Process each timestep
        current_time = historical_start_time + timedelta(hours=3)
        for step_hours in steps:
            logger.info(f"Processing historical step {step_hours}h")
            
            # Select data for this specific step (convert hours to Timedelta)
            step_data = ds.sel(step=pd.Timedelta(hours=step_hours))
            
            for place_name, location_info in LOCATIONS.items():
                lat = location_info["lat"]
                lon = location_info["lon"]
                
                # Pull the closest data location for this timestep
                precip_values = step_data["tp"].sel(
                    latitude=lat, longitude=lon, method="nearest"
                )
                
                # Total precipitation is returned in meters
                precip_m = float(precip_values.values)
                
                # Subtract running precipitation to get incremental precipitation
                # Convert to millimeters divided by 3 hour period to get intensity mm/hr
                precip_mm = ((precip_m - running_precip_m[place_name]) * 1000) / 3
                
                if precip_mm < 0:
                    logger.warning(
                        f"Negative historical precipitation detected for {place_name} at {current_time}: "
                        f"precip_mm={precip_mm:.4f}, precip_m={precip_m:.6f}, running={running_precip_m[place_name]:.6f}. "
                        f"Setting to 0.0"
                    )
                    precip_mm = 0.0
                
                # Set running total for next iteration
                running_precip_m[place_name] = precip_m
                
                # Calculate timestamp in Alaska timezone
                ts_alaska = current_time.astimezone(alaska_tz)
                
                historical_data[place_name].append(
                    {"timestamp": ts_alaska.isoformat(), "precip_mm": precip_mm}
                )
            
            current_time += timedelta(hours=3)
        
        ds.close()
        
        # Clean up temp file
        if os.path.exists(temp_file):
            os.remove(temp_file)
        
        logger.info(f"Successfully retrieved {len(steps)} historical timesteps")
        
        if historical_data and any(historical_data.values()):
            return historical_data
        else:
            logger.error("No historical data retrieved")
            return None

    except Exception as e:
        logger.exception(f"Error retrieving historical ECMWF data with client: {e}")
        # Clean up temp file on error
        if 'temp_file' in locals() and os.path.exists(temp_file):
            os.remove(temp_file)
        return None


def get_forecast_precipitation_with_s3(forecast_time, max_forecast_hours):
    """
    Retrieve ECMWF Open Data forecast precipitation for Craig and Kasaan.
    Downloads directly from ECMWF's public S3 bucket to avoid API rate limits.
    Data is available in 3 hour intervals starting at the 00z or 12z initialization of the model.

    Args:
        forecast_time: UTC initialization time (00z or 12z)
        max_forecast_hours: Maximum forecast hours from initialization to download

    Returns dict with Craig and Kasaan's data or None if unavailable.
    """

    # Download from ECMWF's public S3 bucket instead of using rate-limited API
    try:
        logger.info(
            f"Downloading ECMWF forecast from S3 bucket for {forecast_time.strftime('%Y-%m-%d %HZ')}"
        )

        # ECMWF S3 bucket structure: s3://ecmwf-forecasts/{date}/{time}z/ifs/0p25/oper/
        # Files: {date}{time}0000-{step}h-oper-fc.grib2
        date_str = forecast_time.strftime("%Y%m%d")
        time_str = f"{forecast_time.hour:02d}z"
        base_path = f"{date_str}/{time_str}/ifs/0p25/oper"

        forecast_data = {}
        for place_name in LOCATIONS.keys():
            forecast_data[place_name] = []

        # This is the precipitation accumulated up to the previous timestep
        # Required to subtract this value to get incremental precipitation.
        running_precip_m = {place_name: 0.0 for place_name in LOCATIONS.keys()}

        for step_hours in range(3, max_forecast_hours + 3, 3):
            grib_file = f"/tmp/ecmwf_fc_{forecast_time.strftime('%Y%m%d%H')}_{step_hours}h.grib2"
            s3_key = f"{base_path}/{date_str}{forecast_time.hour:02d}0000-{step_hours}h-oper-fc.grib2"

            logger.info(
                f"Downloading step {step_hours}h from s3://{ecmwf_bucket}/{s3_key}"
            )

            max_retries = 5
            base_retry_delay = 3  # Increased from 2

            # Sometimes the S3 bucket returns SlowDown errors which require
            # retrying the download so that we don't miss a step.
            for attempt in range(max_retries):
                try:
                    ecmwf_s3_client.download_file(ecmwf_bucket, s3_key, grib_file)

                    # Parse GRIB file for this timestep - filter to only total precipitation
                    # to avoid conflicts from multiple variables at different heights
                    ds = xr.open_dataset(
                        grib_file,
                        engine="cfgrib",
                        backend_kwargs={"filter_by_keys": {"shortName": "tp"}},
                    )

                    for place_name, location_info in LOCATIONS.items():
                        lat = location_info["lat"]
                        lon = location_info["lon"]

                        # Pull the closest data location for this timestep
                        precip_values = ds["tp"].sel(
                            latitude=lat, longitude=lon, method="nearest"
                        )

                        ts = forecast_time + timedelta(hours=step_hours)
                        ts_alaska = ts.astimezone(alaska_tz)

                        # Total precipitation is returned in meters
                        precip_m = float(precip_values.values)

                        # Subtract running precipitation to get incremental precipitation.
                        # Convert to millimeters divided by 3 hour period to get intensity mm/hr
                        precip_mm = (
                            (precip_m - running_precip_m[place_name]) * 1000
                        ) / 3

                        if precip_mm < 0:
                            logger.warning(
                                f"Negative forecast precipitation detected for {place_name} at step {step_hours}h: "
                                f"precip_mm={precip_mm:.4f}, precip_m={precip_m:.6f}, running={running_precip_m[place_name]:.6f}. "
                                f"Setting to 0.0"
                            )
                            precip_mm = 0.0

                        # Set running total for next iteration
                        running_precip_m[place_name] = precip_m

                        forecast_data[place_name].append(
                            {"timestamp": ts_alaska.isoformat(), "precip_mm": precip_mm}
                        )

                    ds.close()

                    # Remove the GRIB file after being processed
                    if os.path.exists(grib_file):
                        os.remove(grib_file)

                    # Add a small delay between successful downloads to avoid rate limiting
                    time.sleep(0.5 + random.uniform(0, 0.5))  # 0.5-1.0 second delay

                    # Break out of loop if we're successful
                    break

                except ClientError as e:
                    error_code = e.response.get("Error", {}).get("Code", "")
                    if attempt < max_retries - 1:
                        # Check if it's a SlowDown or rate limit error
                        if error_code in ["SlowDown", "ServiceUnavailable", "503"]:
                            # Exponential backoff with jitter
                            retry_delay = base_retry_delay * (2**attempt)
                            jitter = random.uniform(
                                0, retry_delay * 0.3
                            )  # Add up to 30% jitter
                            total_delay = retry_delay + jitter
                            logger.warning(
                                f"SlowDown error on step {step_hours}h (attempt {attempt + 1}/{max_retries}), "
                                f"retrying in {total_delay:.1f}s..."
                            )
                            time.sleep(total_delay)
                        else:
                            logger.error(f"Error downloading step {step_hours}h: {e}")
                            # If we can't get a timestep, abort
                            return None
                    else:
                        logger.error(
                            f"Failed to download step {step_hours}h after {max_retries} attempts: {e}"
                        )
                        # Clean up partial file if it exists
                        if os.path.exists(grib_file):
                            os.remove(grib_file)
                        # If we can't get a timestep, abort
                        return None
                except Exception as e:
                    error_str = str(e)
                    if attempt < max_retries - 1:
                        # Check if it's a SlowDown error in the error string
                        if "SlowDown" in error_str or "503" in error_str:
                            # Exponential backoff with jitter
                            retry_delay = base_retry_delay * (2**attempt)
                            jitter = random.uniform(0, retry_delay * 0.3)
                            total_delay = retry_delay + jitter
                            logger.warning(
                                f"SlowDown error on step {step_hours}h (attempt {attempt + 1}/{max_retries}), "
                                f"retrying in {total_delay:.1f}s..."
                            )
                            time.sleep(total_delay)
                        else:
                            logger.error(f"Error processing step {step_hours}h: {e}")
                            # If we can't get a timestep, abort
                            return None
                    else:
                        logger.error(
                            f"Failed to download step {step_hours}h after {max_retries} attempts: {e}"
                        )
                        # Clean up partial file if it exists
                        if os.path.exists(grib_file):
                            os.remove(grib_file)
                        # If we can't get a timestep, abort
                        return None

        return forecast_data

    except Exception as e:
        logger.exception(f"Error downloading ECMWF forecast from S3: {e}")
        return None


def get_forecast_precipitation_with_client(forecast_time, max_forecast_hours):
    """
    TEST VERSION: Retrieve ECMWF forecast using the ecmwf-opendata Python client.
    This approach filters to only 'tp' (total precipitation) parameter, reducing download
    size by ~99% compared to downloading full GRIB2 files (20 MB vs 3.3 GB per run).
    
    Note: The ECMWF OpenData API doesn't support spatial subsetting, but parameter
    filtering alone provides massive bandwidth savings.
    
    Args:
        forecast_time: UTC initialization time (00z or 12z)
        max_forecast_hours: Maximum forecast hours from initialization to download

    Returns dict with Craig and Kasaan's data or None if unavailable.
    """
    try:
        logger.info(
            f"Downloading ECMWF forecast using ecmwf.opendata client for "
            f"{forecast_time.strftime('%Y-%m-%d %HZ')}, fetching {max_forecast_hours} hours"
        )
        
        date_str = forecast_time.strftime("%Y%m%d")
        time_hour = forecast_time.hour
        
        # Generate list of steps we need (3, 6, 9, ..., max_forecast_hours)
        steps = list(range(3, max_forecast_hours + 3, 3))
        
        logger.info(f"Requesting {len(steps)} timesteps: {steps}")
        
        # Download to a temporary file
        temp_file = f"/tmp/ecmwf_client_{date_str}{time_hour:02d}.grib2"
        
        # Retrieve all timesteps in one batch, filtering to only total precipitation
        # Note: ECMWF OpenData API doesn't support spatial subsetting ('area' parameter)
        # But filtering to just 'tp' reduces download from ~3.3 GB to ~20 MB (99.4% reduction)
        retrieve_with_ecmwf_client(
            date=int(date_str),
            time=time_hour,
            stream="oper",
            type="fc",
            step=steps,
            param=["tp"],  # Only total precipitation
            target=temp_file,
        )
        
        logger.info(f"Downloaded to {temp_file}, size: {os.path.getsize(temp_file) / 1024 / 1024:.2f} MB")
        
        # Parse the GRIB file
        forecast_data = {}
        for place_name in LOCATIONS.keys():
            forecast_data[place_name] = []
        
        running_precip_m = {place_name: 0.0 for place_name in LOCATIONS.keys()}
        
        # Open all timesteps at once
        ds = xr.open_dataset(
            temp_file,
            engine="cfgrib",
            backend_kwargs={"filter_by_keys": {"shortName": "tp"}},
        )
        
        # Process each timestep
        for step_hours in steps:
            logger.info(f"Processing step {step_hours}h")
            
            # Select data for this specific step (convert hours to Timedelta)
            step_data = ds.sel(step=pd.Timedelta(hours=step_hours))
            
            for place_name, location_info in LOCATIONS.items():
                lat = location_info["lat"]
                lon = location_info["lon"]
                
                # Pull the closest data location for this timestep
                precip_values = step_data["tp"].sel(
                    latitude=lat, longitude=lon, method="nearest"
                )
                
                ts = forecast_time + timedelta(hours=step_hours)
                ts_alaska = ts.astimezone(alaska_tz)
                
                # Total precipitation is returned in meters
                precip_m = float(precip_values.values)
                
                # Subtract running precipitation to get incremental precipitation
                # Convert to millimeters divided by 3 hour period to get intensity mm/hr
                precip_mm = ((precip_m - running_precip_m[place_name]) * 1000) / 3
                
                if precip_mm < 0:
                    logger.warning(
                        f"Negative forecast precipitation detected for {place_name} at step {step_hours}h: "
                        f"precip_mm={precip_mm:.4f}, precip_m={precip_m:.6f}, running={running_precip_m[place_name]:.6f}. "
                        f"Setting to 0.0"
                    )
                    precip_mm = 0.0
                
                # Set running total for next iteration
                running_precip_m[place_name] = precip_m
                
                forecast_data[place_name].append(
                    {"timestamp": ts_alaska.isoformat(), "precip_mm": precip_mm}
                )
        
        ds.close()
        
        # Clean up temp file
        if os.path.exists(temp_file):
            os.remove(temp_file)
        
        logger.info(f"Successfully retrieved {len(steps)} timesteps")
        return forecast_data
        
    except Exception as e:
        logger.exception(f"Error downloading ECMWF forecast with client: {e}")
        # Clean up temp file on error
        if 'temp_file' in locals() and os.path.exists(temp_file):
            os.remove(temp_file)
        return None


def calculate_forecast_blocks(forecast_data, historical_data):
    """
    Calculate intensity windows for the full 72-hour forecast period.
    For each 3 hour period, calculate:
    - intensity_mm: average rainfall rate (mm/hr) in that discrete 3-hour period (single timestamp)
    - antecedent_mm: total rainfall (mm) in the previous 3 hour periods within ANTECEDENT_PERIOD lookback

    Historical data is prepended to forecast_data to provide
    complete antecedent coverage from the first forecast timestep.
    Returns single array with all forecast timesteps.
    """

    # Combine historical and forecast data
    combined_data = []

    # Add historical data
    for hindcast in historical_data:
        timestamp = datetime.fromisoformat(hindcast["timestamp"])
        combined_data.append((timestamp, hindcast["precip_mm"]))

    # Add forecast data
    for forecast in forecast_data:
        timestamp = datetime.fromisoformat(forecast["timestamp"])
        combined_data.append((timestamp, forecast["precip_mm"]))

    # Sort by time
    combined_data.sort(key=lambda x: x[0])

    # Determine where forecast starts (for calculating forecast_hour)
    historical_count = len(historical_data)

    # Calculate how many timesteps fit in antecedent period
    timesteps_in_antecedent = ANTECEDENT_PERIOD // 3

    forecast_blocks = []

    # Process only the forecast portion of the data
    for i in range(historical_count, len(combined_data)):
        block_end_time = combined_data[i][0]

        # Intensity is ONLY the current 3-hour period
        intensity_mm = combined_data[i][1]

        # Calculate antecedent: total rainfall of previous timesteps within lookback window.
        # Each timestep is a mm/hr rate over 3 hours, so multiply by 3 to get mm.
        # With historical data prepended, we now have full antecedent coverage
        lookback_start_index = i - timesteps_in_antecedent
        antecedent_mm = sum(
            precip * 3 for dt, precip in combined_data[lookback_start_index:i]
        )

        landslide_threshold_upper = landslide_threshold(antecedent_mm)
        landslide_risk_level = landslide_risk(intensity_mm, landslide_threshold_upper)

        # Calculate forecast hour (hours from forecast start, excluding historical)
        forecast_hour = ((i + 1) - historical_count) * 3

        forecast_blocks.append(
            {
                "timestamp": block_end_time.isoformat(),
                "forecast_hour": forecast_hour,
                "intensity_mm": round(intensity_mm, 2),
                "antecedent_mm": round(antecedent_mm, 2),
                "risk_threshold_upper": round(landslide_threshold_upper, 2),
                "risk_level": landslide_risk_level,
            }
        )

    return forecast_blocks


def get_places_from_event(event) -> list[str]:
    if isinstance(event, dict):
        if "place_name" in event and event["place_name"]:
            return [event["place_name"]]
        if "places" in event and isinstance(event["places"], list):
            return event["places"]
    return []


def get_place_id(place_name: str) -> int:
    place_ids = {"Craig": "AK91", "Kasaan": "AK182"}
    return place_ids.get(place_name, None)


def get_recently_completed_places(places: list[str], since: datetime) -> set[str]:
    """
    Return the places in `places` that already have a row with ts at or after `since`.
    """
    placeholders = ", ".join(["%s"] * len(places))
    sql = f"""
    SELECT DISTINCT place_name FROM landslide_risk
    WHERE ts >= %s AND place_name IN ({placeholders})
    """

    conn = pg8000.connect(
        host=DB_HOST, user=DB_USER, password=DB_PASSWORD, database=DB_NAME
    )
    try:
        with conn.cursor() as cur:
            cur.execute(sql, (since, *places))
            return {row[0] for row in cur.fetchall()}
    finally:
        conn.close()


def lambda_handler(event, context):
    places_to_run = get_places_from_event(event)

    # Fail before downloading anything so a misconfigured event doesn't report success
    if not places_to_run:
        logger.error(f"No places provided in event: {event}")
        raise ValueError("No places provided in event")

    unknown_places = [place for place in places_to_run if place not in LOCATIONS]
    if unknown_places:
        logger.error(f"Unknown places provided in event: {unknown_places}")
        raise ValueError(f"Unknown places provided in event: {unknown_places}")

    now = datetime.now(alaska_tz)

    # Skip places that already completed recently (e.g., when this is a retry after
    # another place failed) so they don't get duplicate rows
    recent_since = now - timedelta(minutes=RECENT_RUN_MINUTES)
    recently_completed = get_recently_completed_places(places_to_run, recent_since)
    if recently_completed:
        logger.info(
            f"Skipping places with a row in the last {RECENT_RUN_MINUTES} minutes: "
            f"{sorted(recently_completed)}"
        )
    skipped_places = [p for p in places_to_run if p in recently_completed]
    places_to_run = [p for p in places_to_run if p not in recently_completed]

    if not places_to_run:
        logger.info("All places already completed recently, nothing to do.")
        return {
            "status": "skipped",
            "places_processed": [],
            "places_failed": [],
            "places_skipped": skipped_places,
            "timestamp": now.isoformat(),
        }

    # ECMWF initialization times are in UTC. Before noon Alaska time, use the 00z run
    # for the Alaska date, otherwise use the 12z run. The chosen run is always at least
    # 8 hours old (published ~7.5 hours after initialization), so the code also works
    # when run outside the scheduled midnight and noon times.
    forecast_time = pytz.utc.localize(
        datetime(now.year, now.month, now.day, 12 if now.hour >= 12 else 0)
    )

    if now.hour >= 12:
        # Noon run expires at 1 AM the next day (13 hours later)
        expires_at = (now + timedelta(days=1)).replace(hour=1, minute=0, second=0, microsecond=0)
    else:
        # Midnight run expires at 1 PM same day (13 hours later)
        expires_at = now.replace(hour=13, minute=0, second=0, microsecond=0)

    expires_at_str = expires_at.isoformat()

    # Download enough forecast steps to reach the end of the last Alaska calendar day
    # in the forecast, rounded up to the next 3 hour ECMWF timestep
    forecast_end = alaska_tz.localize(
        datetime.combine(now.date() + timedelta(days=FORECAST_DAYS), datetime.min.time())
    )
    hours_to_forecast_end = (forecast_end - forecast_time).total_seconds() / 3600
    max_forecast_hours = math.ceil(hours_to_forecast_end / 3) * 3

    logger.info(
        f"Forecast window ends at {forecast_end.isoformat()}, downloading steps up to {max_forecast_hours}h"
    )

    logger.info(
        f"Using forecast initialized at {forecast_time.strftime('%Y-%m-%d %HZ')}"
    )

    # Fetch historical ECMWF data for antecedent period
    logger.info(
        f"Retrieving historical ECMWF data using ecmwf.opendata client for {ANTECEDENT_PERIOD}-hour antecedent period..."
    )
    historical_data = get_historical_ecmwf_precipitation_with_client(forecast_time)
    
    # Fallback to S3 if ECMWF client fails
    if historical_data is None:
        logger.warning("ECMWF client method failed for historical data, falling back to S3...")
        historical_data = get_historical_ecmwf_precipitation_with_s3(forecast_time)

    if historical_data is None:
        logger.error("No historical ECMWF data available (both client and S3 failed), aborting processing.")
        raise RuntimeError("No historical ECMWF data available")

    # Fetch forecast data
    # Try client method first (99% bandwidth reduction), fall back to S3 if it fails
    logger.info("Retrieving ECMWF forecast data using ecmwf.opendata client...")
    forecast_data = get_forecast_precipitation_with_client(forecast_time, max_forecast_hours)
    
    # Fallback to S3 if ECMWF client fails
    if forecast_data is None:
        logger.warning("ECMWF client method failed for forecast data, falling back to S3...")
        forecast_data = get_forecast_precipitation_with_s3(forecast_time, max_forecast_hours)

    if forecast_data is None:
        logger.error("No ECMWF forecast data available (both client and S3 failed), aborting processing.")
        raise RuntimeError("No ECMWF forecast data available")

    # Gather gauge data and calculate forecast blocks for every place before writing
    # anything. A place that fails is skipped so the places that succeeded can still
    # be inserted and shown on the website.
    rows = []
    succeeded_places = []
    failed_places = []
    for place_name in places_to_run:
        logger.info(f"Processing {place_name}...")
        try:
            rows.append(
                build_place_row(
                    place_name,
                    now,
                    forecast_time,
                    expires_at_str,
                    forecast_data,
                    historical_data,
                )
            )
            succeeded_places.append(place_name)
        except Exception as e:
            logger.exception(f"Failed to process {place_name}, skipping it: {e}")
            failed_places.append(place_name)

    if not rows:
        logger.error(f"No places could be processed: {failed_places}")
        raise RuntimeError(f"No places could be processed: {failed_places}")

    sql = """
    INSERT INTO landslide_risk (
    ts, place_name, place_id, expires_at,
    realtime_rainfall_mm, realtime_threshold_upper, realtime_risk_level,
    gauge_id, realtime_antecedent_mm, antecedent_period,
    forecast_blocks
    ) VALUES (
    %s, %s, %s, %s,
    %s, %s, %s,
    %s, %s, %s, %s
    )
    """

    # Connect only after all data has been gathered so the connection isn't
    # left idle during downloads or left open if the downloads fail
    conn = pg8000.connect(
        host=DB_HOST, user=DB_USER, password=DB_PASSWORD, database=DB_NAME
    )

    try:
        # Insert all successful places in a single transaction so either every
        # one of them is written or none are
        with conn.cursor() as cur:
            for row in rows:
                cur.execute(sql, row)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    logger.info(f"Successfully inserted rows for {succeeded_places}")

    # Raise after committing the successful places so the run counts as an error
    # and Lambda retries it. The retry skips the places inserted above (they now
    # have a recent row) and only tries the failed places again.
    if failed_places:
        logger.error(
            f"Partial run: inserted {succeeded_places}, failed {failed_places}"
        )
        raise RuntimeError(
            f"Partial run: inserted {succeeded_places}, failed {failed_places}"
        )

    return {
        "status": "ok",
        "places_processed": succeeded_places,
        "places_failed": [],
        "places_skipped": skipped_places,
        "timestamp": now.isoformat(),
        "forecast_available": forecast_data is not None,
    }


def build_place_row(
    place_name, now, forecast_time, expires_at_str, forecast_data, historical_data
):
    """
    Build the landslide_risk row for one place. Raises if the place's data is
    unavailable so the caller can skip it.
    """
    # Get real-time gauge precipitation data
    gauge_data = get_gauge_precipitation(place_name)

    if gauge_data is None:
        raise RuntimeError(f"No Synoptic gauge data available for {place_name}")

    realtime_rainfall_mm = gauge_data["current_precip_mm"]
    realtime_antecedent = gauge_data["antecedent_precip_mm"]
    gauge_id = LOCATIONS[place_name]["gauge_id"]
    realtime_threshold_upper = landslide_threshold(realtime_antecedent)
    realtime_risk_level = landslide_risk(
        realtime_rainfall_mm, realtime_threshold_upper
    )

    # Calculate forecast blocks for this location
    forecast_blocks = None

    if place_name in forecast_data:
        current_location_forecast = forecast_data[place_name]

        # Get historical data for this location if available
        current_location_historical = None
        if historical_data and place_name in historical_data:
            current_location_historical = historical_data[place_name]

        blocks_array = calculate_forecast_blocks(
            current_location_forecast, current_location_historical
        )

        # Calculate current forecast hour based on time since initialization
        hours_since_init = (now - forecast_time).total_seconds() / 3600
        current_forecast_hour = math.ceil(hours_since_init / 3) * 3

        # Filter to blocks from the one containing the current time
        # through the end of the forecast window
        rolling_72hr_blocks = [
            block
            for block in blocks_array
            if block["forecast_hour"] >= current_forecast_hour
        ]

        logger.info(
            f"Rolling forecast window: {len(rolling_72hr_blocks)} windows from hour {current_forecast_hour}"
        )
        if rolling_72hr_blocks:
            logger.info(
                f"First window: hour {rolling_72hr_blocks[0]['forecast_hour']} ending at {rolling_72hr_blocks[0]['timestamp']}"
            )
            logger.info(
                f"Last window: hour {rolling_72hr_blocks[-1]['forecast_hour']} ending at {rolling_72hr_blocks[-1]['timestamp']}"
            )

        # Convert to JSON string for PSQL JSONB column
        forecast_blocks = json.dumps(rolling_72hr_blocks)
    place_id = get_place_id(place_name)

    return (
        now,
        place_name,
        place_id,
        expires_at_str,
        realtime_rainfall_mm,
        realtime_threshold_upper,
        realtime_risk_level,
        gauge_id,
        realtime_antecedent,
        ANTECEDENT_PERIOD,
        forecast_blocks,
    )


if __name__ == "__main__":
    test_event = {"places": ["Craig", "Kasaan"]}
    result = lambda_handler(test_event, None)
    logger.info(f"Lambda handler result: {result}")
