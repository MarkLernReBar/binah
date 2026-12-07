"""Exercise the scheduled runner with a local model and real accepted evidence."""
import json

import pytest
from django.utils import timezone
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from organization_knowledge.models import AcceptedKnowledgeProjection, KnowledgeCandidate
from organization_knowledge.reflection_runner import run_reflection
from organization_knowledge.schedule_families import REFLECTION_TASK_NAME
from organization_knowledge.tasks import run_knowledge_reflection
from task_outbox.envelope import MIGRATED_TASK_NAMES

class ControlledModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "controlled-reflection-test"

    def bind_tools(self, tools, **kwargs):
        assert [getattr(tool, "name", None) for tool in tools] == ["ReflectionCompilation"]
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        bundle = json.loads(
            next(message.content for message in messages if message.type == "human")
        )
        finding = dict(
            schema_version="finding.v1",
            kind="observation",
            statement="Reflection: " + bundle["inputs"][0]["text"],
            supporting_input_ids=[bundle["inputs"][0]["id"]],
            opposing_input_ids=[],
            unknowns=["No comparison cohort"],
            proposed_next_step="Review this observation",
        )
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "ReflectionCompilation",
                                "args": {"findings": [finding]},
                                "id": "reflection-output",
                            }
                        ],
                    )
                )
            ]
        )



@pytest.mark.django_db
def test_reflection_proposes_once_and_leaves_accepted_knowledge_unchanged():
    from organization_knowledge.tests.test_binah_input_bindings import InputBindingIntegrationTest

    fixture = InputBindingIntegrationTest()
    fixture.setUp()
    fixture.declare()
    fixture.submit_and_accept(observed_at=timezone.now().isoformat())
    org = fixture.organization
    org.settings = {**org.settings, "knowledge_reflection_enabled": True}
    with fixture.scope():
        before = AcceptedKnowledgeProjection.all_objects.filter(organization=org).count()
        as_of = timezone.now()
        first = run_reflection(org, as_of=as_of, model=ControlledModel())
        again = run_reflection(org, as_of=as_of, model=ControlledModel())
        assert first["status"] == "awaiting_review"
        assert first["activates_knowledge"] is again["activates_knowledge"] is False
        assert again["status"] == "already_proposed"
        assert first["proposal"]["candidate_id"] == again["proposal"]["candidate_id"]
        assert KnowledgeCandidate.all_objects.filter(organization=org, id=first["proposal"]["candidate_id"],
                                                     claim_type="reflection_finding").exists()
        assert AcceptedKnowledgeProjection.all_objects.filter(organization=org).count() == before


def test_schedule_targets_a_registered_local_task():
    assert run_knowledge_reflection.name == REFLECTION_TASK_NAME
    assert REFLECTION_TASK_NAME in MIGRATED_TASK_NAMES
