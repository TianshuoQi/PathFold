"""Index generation, query-rewrite view selection and validation."""
from pkgutil import extend_path

__path__ = extend_path(__path__, __name__)

from .optimizer import evaluate, optimize

__all__ = ["evaluate", "optimize"]
