"""Constants for ocw-studio"""

ISO_8601_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

STATUS_CREATED = "Created"
STATUS_COMPLETE = "Complete"
STATUS_FAILED = "Failed"

PRODUCTION_NAMES = {"prod", "production"}

DEV_ENDPOINT_URL = "http://10.1.0.100:9000"

PRIORITY_STEPS = 5  # priority range (0 - 4)
DEFAULT_PRIORITY = 2  # Half step of range (0 - 4)

IS_FILTER_REQUIRED = False
