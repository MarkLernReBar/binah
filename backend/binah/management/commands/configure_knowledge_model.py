"""Set a workspace's optional chat model using an operator-supplied credential."""
from getpass import getpass
from urllib.parse import urlsplit

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from binah_providers.model_resolution import save_provider_settings
from users.access_roles import organization_bound
from users.models import Organization


class Command(BaseCommand):
    help = "Configure the model used to suggest and phrase knowledge for one workspace."

    def add_arguments(self, parser):
        parser.add_argument("--workspace", required=True, help="Workspace slug")
        parser.add_argument("--provider", choices=("openai", "openrouter", "openai_compatible"), required=True)
        parser.add_argument("--model", required=True)
        parser.add_argument("--base-url", help="API base URL for a self-hosted OpenAI-compatible model.")

    def handle(self, *args, **options):
        try:
            workspace = Organization.objects.get(slug=options["workspace"], is_active=True)
        except Organization.DoesNotExist as error:
            raise CommandError("No active workspace has this slug.") from error
        base_url = (options["base_url"] or "").strip()
        if options["provider"] == "openai_compatible":
            try:
                url = urlsplit(base_url)
                valid = (url.scheme in {"https", "http"} and url.hostname and not url.username
                         and not url.password and not url.query and not url.fragment)
                _ = url.port  # validates the optional port
            except ValueError:
                valid = False
            if not valid:
                raise CommandError("Supply --base-url with the HTTP or HTTPS address of the model API.")
        elif base_url:
            raise CommandError("--base-url belongs to the openai_compatible provider.")
        key = getpass("Provider API key: ").strip()
        if not key:
            raise CommandError("A provider key is required.")
        with transaction.atomic(), organization_bound(workspace.pk):
            save_provider_settings(
                workspace, provider=options["provider"], model=options["model"], api_key=key,
                api_base_url=base_url
            )
        self.stdout.write(f"Configured {options['model']} for {workspace.slug}.")
