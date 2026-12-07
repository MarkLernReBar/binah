"""Recompile entitlements when subscriptions or plan rows change."""

from __future__ import annotations

from django.db.models.signals import post_save
from django.dispatch import receiver

from licensing.compiler import compile_entitlement_snapshot
from licensing.models import OrganizationSubscription, PlanVersionFeature


@receiver(post_save, sender=OrganizationSubscription)
def recompile_on_subscription_change(sender, instance, **kwargs) -> None:
    compile_entitlement_snapshot(instance.organization, plan_version=instance.plan_version)


@receiver(post_save, sender=PlanVersionFeature)
def recompile_subscriptions_for_plan_feature(sender, instance, **kwargs) -> None:
    plan_version = instance.plan_version
    for subscription in OrganizationSubscription.objects.filter(plan_version=plan_version):
        compile_entitlement_snapshot(subscription.organization, plan_version=plan_version)
