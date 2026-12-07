from django.apps import AppConfig


class CommandCenterConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "command_center"

    def ready(self):
        """Register this app's capabilities, authority hooks and schedule families."""
        from command_center.agentic_policy import (
            register_agentic_policy_capabilities,
            register_pre_effect_authority_validators,
        )
        from command_center.runtime_service import register_engine_stage_authority_handlers
        from command_center.schedule_families import register_command_center_schedule_families

        register_agentic_policy_capabilities()
        register_pre_effect_authority_validators()
        register_engine_stage_authority_handlers()
        register_command_center_schedule_families()
