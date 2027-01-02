from celery import Celery
from api.config import settings

celery_app = Celery(
    "reel_maker",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=[
        "worker.tasks.enrich_context",
        "worker.tasks.generate",
        "worker.tasks.render",
        "worker.tasks.publish",
        "worker.tasks.maintenance",
        "worker.tasks.metrics",
        "worker.tasks.learning_backup",
        "worker.tasks.learning_lesson",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,

    # Reliability: ack only after the task returns so a killed worker
    # requeues the message rather than silently losing it.
    task_acks_late=True,
    task_reject_on_worker_lost=True,

    # A redelivery of a still-running job is a safe no-op (the atomic claim rejects it: only a
    # pending job runs), so this does not need to exceed every task's max_runtime_s (generate's
    # cap is 4 h). It only needs to outlast normal broker/worker hiccups.
    broker_transport_options={"visibility_timeout": 7200},

    # Prevent any one worker from hoarding multiple long tasks.
    worker_prefetch_multiplier=1,

    task_track_started=True,

    # Restart render workers after N tasks to reclaim MoviePy/ffmpeg memory.
    worker_max_tasks_per_child=10,

    task_routes={
        "worker.tasks.render.render_cut":                   {"queue": "rendering"},
        "worker.tasks.generate.generate_guide":             {"queue": "generation"},
        "worker.tasks.enrich_context.enrich_context":       {"queue": "generation"},
        # I/O-bound (network upload), not CPU-bound — belongs with generation, not rendering.
        "worker.tasks.publish.publish_cut":                 {"queue": "generation"},
        "worker.tasks.metrics.pull_publish_metrics":        {"queue": "generation"},
        # Beat publishes this by name; without a route it lands on the default
        # "celery" queue, which neither documented worker consumes.
        "worker.tasks.maintenance.reap_stuck_jobs":         {"queue": "generation"},
        "worker.tasks.maintenance.remove_unused_files":     {"queue": "rendering"},  # never beside a render
        "worker.tasks.learning_backup.back_up_learning":    {"queue": "generation"},
        # A lesson can take an hour. On the generation queue four of them would hold up every reel, the reaper and publishing.
        "worker.tasks.learning_lesson.make_lesson":         {"queue": "learning"},
        "worker.tasks.learning_lesson.keep_lessons_coming": {"queue": "learning"},
    },

    # Celery beat schedule for periodic maintenance.
    beat_schedule={
        "reap-stuck-jobs": {
            "task": "worker.tasks.maintenance.reap_stuck_jobs",
            "schedule": 60.0,  # every 60 s
            # It shares the generation queue with long jobs; a starved reaper must not leave an
            # hour of stale messages to drain in a burst once a slot frees up.
            "options": {"expires": 55},
        },
        "pull-publish-metrics": {
            "task": "worker.tasks.metrics.pull_publish_metrics",
            "schedule": 6 * 60 * 60.0,  # every 6 h — engagement doesn't need finer granularity
        },
        "remove-unused-files": {
            "task": "worker.tasks.maintenance.remove_unused_files",
            "schedule": 6 * 60 * 60.0,  # not daily: the count starts again whenever the app is updated
            "options": {"expires": 5 * 60 * 60},
        },
        "back-up-learning": {
            "task": "worker.tasks.learning_backup.back_up_learning",
            "schedule": 60 * 60.0,  # every hour, but it makes one backup per household day
            "options": {"expires": 55 * 60},
        },
        "keep-lessons-coming": {
            "task": "worker.tasks.learning_lesson.keep_lessons_coming",
            "schedule": 120.0,  # one step each time; does nothing while a step runs, or when enough lessons wait
            "options": {"expires": 110},
        },
    },
)
