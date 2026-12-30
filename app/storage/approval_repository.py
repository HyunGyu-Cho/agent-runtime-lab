from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.storage.database import pooled_connection
from app.storage.state_machine import validate_transition
from app.storage.step_repository import JobOwnershipLostError


# 승인 상태 충돌 예외
class ApprovalConflictError(RuntimeError):
    pass


# 자기가 요청한 작업을 승인하려는 경우의 예외
class SelfApprovalError(RuntimeError):
    pass


# 1. 승인 요청 생성
def create_approval(
    job: dict,
    step_number: int,
    action: dict,
    used_tokens: int,
) -> dict:

    run_id = job["run_id"]

    tool_name = action["name"]
    arguments = action["arguments"]

    # 멱등성 키 생성
    idempotency_key = f"{run_id}:{step_number}:{tool_name}"

    # 상태 전이 검증
    validate_transition(
        "RUNNING",
        "WAITING_APPROVAL",
    )

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # Job 소유권 검증 및 반환
            cursor.execute(
                """
                UPDATE jobs
                SET status = 'WAITING_APPROVAL',
                    worker_id = NULL,
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE id = %s
                  AND run_id = %s
                  AND worker_id = %s
                  AND attempts = %s
                  AND status = 'RUNNING'
                  AND lease_expires_at > clock_timestamp()
                RETURNING id
                """,
                (
                    job["id"],
                    run_id,
                    job["worker_id"],
                    job["attempts"],
                ),
            )

            updated_job = cursor.fetchone()

            if updated_job is None:

                raise JobOwnershipLostError(
                    "Job ownership lost"
                )

            # Run 상태 변경 및 제안에 쓴 토큰 저장
            cursor.execute(
                """
                UPDATE runs
                SET status = 'WAITING_APPROVAL',
                    used_tokens = %s,
                    updated_at = NOW()
                WHERE id = %s
                  AND status = 'RUNNING'
                  AND current_step = %s
                RETURNING id
                """,
                (
                    used_tokens,
                    run_id,
                    step_number - 1,
                ),
            )

            updated_run = cursor.fetchone()

            if updated_run is None:

                raise RuntimeError(
                    "Run status or step conflict"
                )

            # 승인 요청 저장
            cursor.execute(
                """
                INSERT INTO approvals (
                    run_id,
                    step_number,
                    tool_name,
                    arguments,
                    idempotency_key
                )
                VALUES (%s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    run_id,
                    step_number,
                    tool_name,
                    Jsonb(arguments),
                    idempotency_key,
                ),
            )

            approval = cursor.fetchone()

            return approval


# 2. 승인 요청 ID로 조회
def get_approval(
    approval_id: UUID,
) -> dict | None:

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            cursor.execute(
                """
                SELECT *
                FROM approvals
                WHERE id = %s
                """,
                (approval_id,),
            )

            return cursor.fetchone()


# 3. Run ID와 Step 번호로 승인 요청 조회
def get_approval_by_step(
    run_id: UUID,
    step_number: int,
) -> dict | None:

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            cursor.execute(
                """
                SELECT *
                FROM approvals
                WHERE run_id = %s
                  AND step_number = %s
                """,
                (
                    run_id,
                    step_number,
                ),
            )

            return cursor.fetchone()


# 4. 승인 및 거절 공통 처리
def decide_approval(
    approval_id: UUID,
    approved: bool,
    decided_by: str,
    rejection_reason: str | None = None,
) -> dict:

    # 변경할 상태 결정
    if approved:

        approval_status = "APPROVED"
        next_status = "QUEUED"
        rejection_reason = None

    else:

        approval_status = "REJECTED"
        next_status = "CANCELLED"

    # 상태 전이 검증
    validate_transition(
        "WAITING_APPROVAL",
        next_status,
    )

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # 승인 요청 상태 변경
            cursor.execute(
                """
                UPDATE approvals
                SET status = %s,
                    decided_by = %s,
                    decided_at = NOW(),
                    rejection_reason = %s
                WHERE id = %s
                  AND status = 'PENDING'
                RETURNING *
                """,
                (
                    approval_status,
                    decided_by,
                    rejection_reason,
                    approval_id,
                ),
            )

            approval = cursor.fetchone()

            # 승인 요청이 없거나 이미 처리된 경우
            if approval is None:

                cursor.execute(
                    """
                    SELECT id
                    FROM approvals
                    WHERE id = %s
                    """,
                    (approval_id,),
                )

                if cursor.fetchone() is None:

                    raise LookupError(
                        "Approval not found"
                    )

                raise ApprovalConflictError(
                    "Approval already decided"
                )

            run_id = approval["run_id"]

            # 자기 요청은 승인할 수 없다. 예외가 나면 위의 변경도 취소된다.
            # 거절은 작업이 취소될 뿐이라 허용한다.
            if approved:

                cursor.execute(
                    "SELECT requested_by FROM runs WHERE id = %s",
                    (run_id,),
                )

                if cursor.fetchone()["requested_by"] == decided_by:

                    raise SelfApprovalError(
                        "Cannot approve own request"
                    )

            # Job 상태 변경
            cursor.execute(
                """
                UPDATE jobs
                SET status = %s,
                    available_at = NOW(),
                    updated_at = NOW()
                WHERE run_id = %s
                  AND status = 'WAITING_APPROVAL'
                RETURNING id
                """,
                (
                    next_status,
                    run_id,
                ),
            )

            updated_job = cursor.fetchone()

            if updated_job is None:

                raise ApprovalConflictError(
                    "Job status conflict"
                )

            # Run 상태 변경
            cursor.execute(
                """
                UPDATE runs
                SET status = %s,
                    updated_at = NOW()
                WHERE id = %s
                  AND status = 'WAITING_APPROVAL'
                RETURNING id
                """,
                (
                    next_status,
                    run_id,
                ),
            )

            updated_run = cursor.fetchone()

            if updated_run is None:

                raise ApprovalConflictError(
                    "Run status conflict"
                )

            return approval


# 5. 승인 처리
def approve_approval(
    approval_id: UUID,
    decided_by: str,
) -> dict:

    return decide_approval(
        approval_id=approval_id,
        approved=True,
        decided_by=decided_by,
    )


# 6. 거절 처리
def reject_approval(
    approval_id: UUID,
    decided_by: str,
    rejection_reason: str,
) -> dict:

    return decide_approval(
        approval_id=approval_id,
        approved=False,
        decided_by=decided_by,
        rejection_reason=rejection_reason,
    )