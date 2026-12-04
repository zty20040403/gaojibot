"""Existing request-id syntax shared by VM and job-scoped actions."""
import re

REQUEST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
