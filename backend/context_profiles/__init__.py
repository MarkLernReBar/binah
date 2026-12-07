"""Context Profiles module boundary."""

__all__ = ["ContextProfile", "compile_agent_context_pack", "require_context_profile"]


def __getattr__(name: str):
    if name == "ContextProfile":
        from .models import ContextProfile

        return ContextProfile
    if name == "compile_agent_context_pack":
        from .compilation import compile_agent_context_pack

        return compile_agent_context_pack
    if name == "require_context_profile":
        from .selectors import require_context_profile

        return require_context_profile
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
