"""Test URL composition for this app's routes.

The project URLconf (``binah.urls``) already carries the canonical line::

    path("api/v1/context-profiles/", include("context_profiles.urls")),

It is not used as this suite's ``ROOT_URLCONF`` because it belongs to the
integrating change and, while sibling slices are landing, imports URL modules
whose apps are not importable in this checkout yet -- a failure in another
surface would then read as a failure of this one. This module mounts the same
line at the same absolute path, so ``reverse("context_profiles:...")`` and the
path the frontend client calls are still verified against the real mount point
rather than a re-invented one.

The route contract being pinned, verbatim from the source:

* ``GET/POST  /api/v1/context-profiles/``
* ``GET/PUT/PATCH/DELETE /api/v1/context-profiles/<uuid>/``
* ``GET /api/v1/context-profiles/selection/?surface=..&engine=..``

and there is no legacy ``/api/v1/ai-learning/context-profiles/`` alias -- the
source removed it, and a test asserts its absence.
"""

from django.urls import include, path

urlpatterns = [
    path("api/v1/context-profiles/", include("context_profiles.urls")),
]
