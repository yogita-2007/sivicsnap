from sqlalchemy import Boolean, CheckConstraint, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Office(Base):
    __tablename__ = "offices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    city: Mapped[str] = mapped_column(String(100), nullable=False)
    department: Mapped[str] = mapped_column(String(50), nullable=False)
    email: Mapped[str] = mapped_column(String(254), unique=True, nullable=False)
    phone: Mapped[str] = mapped_column(String(50), nullable=False)
    officer_name: Mapped[str] = mapped_column(String(150), nullable=False)
    office_id_proof: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="Pending")
    north: Mapped[float] = mapped_column(Float, nullable=False)
    south: Mapped[float] = mapped_column(Float, nullable=False)
    east: Mapped[float] = mapped_column(Float, nullable=False)
    west: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[str] = mapped_column(String, nullable=False, default="")
    users: Mapped[list["User"]] = relationship(back_populates="office")
    reports: Mapped[list["Report"]] = relationship(back_populates="office")

    __table_args__ = (
        CheckConstraint("status IN ('Pending', 'Approved', 'Rejected')", name="ck_offices_status"),
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(254), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    office_id: Mapped[int | None] = mapped_column(ForeignKey("offices.id"))
    created_at: Mapped[str] = mapped_column(String, nullable=False, default="")
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    office: Mapped[Office | None] = relationship(back_populates="users")
    notifications: Mapped[list["Notification"]] = relationship(back_populates="user")

    __table_args__ = (CheckConstraint("role IN ('admin', 'office')", name="ck_users_role"),)


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    photo_path: Mapped[str] = mapped_column(Text, nullable=False)
    repair_photo_path: Mapped[str | None] = mapped_column(Text)
    latitude: Mapped[float] = mapped_column(Float, nullable=False)
    longitude: Mapped[float] = mapped_column(Float, nullable=False)
    accuracy_meters: Mapped[float | None] = mapped_column(Float)
    address_text: Mapped[str] = mapped_column(Text, nullable=False)
    problem_type: Mapped[str] = mapped_column(String(100), nullable=False)
    department: Mapped[str] = mapped_column(String(50), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    complaint_letter: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="Sent")
    upvote_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    updated_at: Mapped[str] = mapped_column(String, nullable=False, default="")
    fixed_at: Mapped[str | None] = mapped_column(String)
    citizen_id: Mapped[str | None] = mapped_column(String(36))
    priority_score: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    followup_open: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    followup_status: Mapped[str | None] = mapped_column(String(30))
    office_id: Mapped[int | None] = mapped_column(ForeignKey("offices.id"))
    office: Mapped[Office | None] = relationship(back_populates="reports")
    history: Mapped[list["ComplaintHistory"]] = relationship(back_populates="report")
    votes: Mapped[list["Vote"]] = relationship(back_populates="report")
    verifications: Mapped[list["RepairVerification"]] = relationship(back_populates="report")

    __table_args__ = (
        CheckConstraint("status IN ('Sent', 'Received', 'Work started', 'Fixed')", name="ck_reports_status"),
    )


class Vote(Base):
    __tablename__ = "votes"

    report_id: Mapped[int] = mapped_column(ForeignKey("reports.id", ondelete="CASCADE"), primary_key=True)
    voter_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    report: Mapped[Report] = relationship(back_populates="votes")

    __table_args__ = (UniqueConstraint("report_id", "voter_id", name="uq_votes_report_voter"),)


class ComplaintHistory(Base):
    __tablename__ = "complaint_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("reports.id", ondelete="CASCADE"), nullable=False)
    old_status: Mapped[str | None] = mapped_column(String(30))
    new_status: Mapped[str] = mapped_column(String(30), nullable=False)
    changed_by: Mapped[str] = mapped_column(String(254), nullable=False)
    remarks: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    report: Mapped[Report] = relationship(back_populates="history")


class RepairVerification(Base):
    __tablename__ = "repair_verifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("reports.id", ondelete="CASCADE"), nullable=False)
    citizen_response: Mapped[str] = mapped_column(String(30), nullable=False)
    admin_decision: Mapped[str] = mapped_column(String(30), nullable=False, default="Pending")
    remarks: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    reviewed_at: Mapped[str | None] = mapped_column(String)
    report: Mapped[Report] = relationship(back_populates="verifications")


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    report_id: Mapped[int | None] = mapped_column(ForeignKey("reports.id", ondelete="CASCADE"))
    message: Mapped[str] = mapped_column(Text, nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    user: Mapped[User] = relationship(back_populates="notifications")


class EscalationLog(Base):
    __tablename__ = "escalation_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("reports.id", ondelete="CASCADE"), nullable=False)
    office_id: Mapped[int | None] = mapped_column(ForeignKey("offices.id", ondelete="SET NULL"))
    escalation_reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    resolved_at: Mapped[str | None] = mapped_column(String)
