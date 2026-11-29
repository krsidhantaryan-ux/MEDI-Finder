"""MEDI-Finder Flask Application Package."""


def __getattr__(name):
    if name == "app":
        from MediFinder.app import app
        return app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["app"]
