"""Database models."""

from app.models.assistant import (
    ActionStatus,
    KeyValue,
    Memory,
    PendingAction,
    PushDevice,
    SentNotification,
)
from app.models.auth import ApiToken
from app.models.chats import Chat, ChatMessage, QueuedMessage
from app.models.files import Base, File, FileChunk, FileStatus
from app.models.health import (
    BodyDaily,
    BodyWeight,
    Exercise,
    Food,
    FoodEntry,
    SavedMeal,
    TemplateExercise,
    TemplateVersion,
    WaterEntry,
    WorkoutSession,
    WorkoutSet,
    WorkoutTemplate,
)
from app.models.mail import MailAccount, MailMessage, MailSender

__all__ = [
    "ActionStatus",
    "ApiToken",
    "Base",
    "BodyDaily",
    "BodyWeight",
    "Chat",
    "ChatMessage",
    "Exercise",
    "File",
    "FileChunk",
    "FileStatus",
    "Food",
    "FoodEntry",
    "KeyValue",
    "MailAccount",
    "MailMessage",
    "MailSender",
    "Memory",
    "PendingAction",
    "PushDevice",
    "QueuedMessage",
    "SavedMeal",
    "SentNotification",
    "TemplateExercise",
    "TemplateVersion",
    "WaterEntry",
    "WorkoutSession",
    "WorkoutSet",
    "WorkoutTemplate",
]
