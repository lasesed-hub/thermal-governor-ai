"""thermal-governor-ai — a tiny, zero-dependency thermal guardian for AI / render jobs.

Watches CPU / GPU temperatures and, only when explicitly asked with ``--apply``,
throttles or pauses the *targeted* worker processes so the machine can cool down,
then resumes them automatically once temperatures drop below the resume threshold.
"""

__version__ = "0.1.0"
__all__ = ["__version__"]
