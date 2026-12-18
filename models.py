from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

# osTicket stores thread entry bodies (messages, notes, and a ticket's
# initial message) in ost_thread_entry.body, a MySQL TEXT column - max
# 65535 bytes. Without this, an oversized body reaches the DB and fails
# there, surfacing as a generic 500 instead of a clean 422.
MAX_THREAD_ENTRY_BODY_LENGTH = 65535

# Values allowed by osTicket's ost_ticket.source enum.
TicketSource = Literal["Web", "Email", "Phone", "API", "Other"]


# --- Request Models ---
class TicketCreate(BaseModel):
    user_id: int
    subject: str
    message: str = Field(max_length=MAX_THREAD_ENTRY_BODY_LENGTH)
    topic_id: Optional[int] = None
    dept_id: Optional[int] = None
    # Channel the ticket came from. When omitted, osTicket's column default
    # ('Other') is kept, so existing clients see no change.
    source: Optional[TicketSource] = None
    # Agent in whose name the ticket is created (osTicket's ost_staff.staff_id). The ticket's
    # "created" event names this agent, as tickets opened by an agent do. Without it the event
    # names the requester, as osTicket does for tickets from its own API or email.
    staff_id: Optional[int] = Field(default=None, ge=1)
    # Ticket priority (osTicket's ost_ticket_priority.priority_id). Without it the ticket gets
    # the "Normal" priority.
    priority_id: Optional[int] = Field(default=None, ge=1)


class CreatedEventCreate(BaseModel):
    # Same meaning as TicketCreate.staff_id.
    staff_id: Optional[int] = Field(default=None, ge=1)


class UserCreate(BaseModel):
    # Lengths match ost_user.name and ost_user_email.address (varchar(128)).
    name: str = Field(min_length=1, max_length=128)
    email: str = Field(min_length=3, max_length=128, pattern=r"^[^@\s]+@[^@\s]+$")


class NoteCreate(BaseModel):
    body: str = Field(max_length=MAX_THREAD_ENTRY_BODY_LENGTH)
    title: Optional[str] = None
    poster: Optional[str] = "API"


class MessageCreate(BaseModel):
    type: Optional[str] = "M"
    body: str = Field(max_length=MAX_THREAD_ENTRY_BODY_LENGTH)
    title: Optional[str] = None
    poster: Optional[str] = "API"
    # A message (type M) on a closed ticket reopens it, as osTicket does for a reply from the
    # requester. False keeps the ticket closed (e.g. for auto-replies).
    reopen: bool = True


class StatusUpdateRequest(BaseModel):
    status_id: int


class DepartmentUpdateRequest(BaseModel):
    dept_id: int


class TeamUpdateRequest(BaseModel):
    team_id: int


class MessageUpdateRequest(BaseModel):
    title: Optional[str] = None
    body: Optional[str] = Field(None, max_length=MAX_THREAD_ENTRY_BODY_LENGTH)


# --- Response Models ---
class HealthResponse(BaseModel):
    status: str
    database: str


class TopicResponse(BaseModel):
    topic_id: int
    topic: str
    ispublic: int


class DepartmentResponse(BaseModel):
    id: int
    name: str


class TeamResponse(BaseModel):
    team_id: int
    name: str


class MessagesResponse(BaseModel):
    ticket_id: int
    thread_id: int
    entry_id: int
    staff_id: Optional[int] = None
    user_id: Optional[int] = None
    type: str
    poster: str
    editor: Optional[int] = None
    editor_type: Optional[str] = None
    source: Optional[str] = None
    format: Optional[str] = None
    subject: Optional[str] = None
    message: Optional[str] = None
    created: datetime
    updated: Optional[datetime] = None


class StatusResponse(BaseModel):
    id: int
    name: str
    state: str


class UserResponse(BaseModel):
    id: int
    name: str
    email: Optional[str] = None
    created: datetime
    updated: Optional[datetime] = None


class PaginatedUserResponse(BaseModel):
    total: int
    limit: int
    offset: int
    next: Optional[str] = None
    previous: Optional[str] = None
    items: List[UserResponse]


class TicketItem(BaseModel):
    ticket_id: int
    number: str
    created: datetime
    status_id: int
    status_name: str
    topic_id: Optional[int] = None
    topic_name: Optional[str] = None
    dept_id: Optional[int] = None
    dept_name: Optional[str] = None
    team_id: Optional[int] = None
    team_name: Optional[str] = None
    user_id: int
    user_name: str
    user_email: Optional[str] = None
    subject: Optional[str] = None
    message: Optional[str] = None
    closed: Optional[datetime] = None
    custom_fields: Optional[dict] = None


class PaginatedTicketResponse(BaseModel):
    total: int
    limit: int
    offset: int
    next: Optional[str] = None
    previous: Optional[str] = None
    items: List[TicketItem]


class TicketCreateResponse(BaseModel):
    ticket_id: int
    number: str
    # The ticket's thread and its initial message, so a client can attach
    # files to that message without a follow-up GET /tickets/{id}/messages.
    thread_id: int
    entry_id: int


class CreatedEventResponse(BaseModel):
    ticket_id: int
    event_id: int


class LastUpdateResponse(BaseModel):
    ticket_id: int
    lastupdate: datetime


class AttachmentResponse(BaseModel):
    file_id: int


class AttachmentsResponse(BaseModel):
    ticket_id: int
    attachment_id: int
    file_id: int
    thread_id: int
    entry_id: int
    name: str
    type: str
    size: int
    inline: int
    created: datetime
    cid: Optional[str] = None
    content: Optional[str] = None


class NoteResponse(BaseModel):
    entry_id: int


class MessageResponse(BaseModel):
    thread_id: int
    entry_id: int
    # True when the message reopened a closed ticket.
    reopened: bool = False


class CloseResponse(BaseModel):
    status: str


class UpdateResponse(BaseModel):
    status: str
