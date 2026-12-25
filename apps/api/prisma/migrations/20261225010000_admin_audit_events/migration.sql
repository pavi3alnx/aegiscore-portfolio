CREATE TYPE "AdminAuditAction" AS ENUM ('USER_ROLES_REPLACED');

CREATE TABLE "admin_audit_events" (
  "id" UUID NOT NULL,
  "actor_id" UUID NOT NULL,
  "target_user_id" UUID NOT NULL,
  "action" "AdminAuditAction" NOT NULL,
  "previous_state" JSONB NOT NULL,
  "new_state" JSONB NOT NULL,
  "occurred_at" TIMESTAMPTZ(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT "admin_audit_events_pkey" PRIMARY KEY ("id"),
  CONSTRAINT "admin_audit_events_actor_id_fkey" FOREIGN KEY ("actor_id") REFERENCES "users"("id") ON DELETE RESTRICT ON UPDATE CASCADE,
  CONSTRAINT "admin_audit_events_target_user_id_fkey" FOREIGN KEY ("target_user_id") REFERENCES "users"("id") ON DELETE RESTRICT ON UPDATE CASCADE
);

CREATE INDEX "admin_audit_events_occurred_at_id_idx" ON "admin_audit_events"("occurred_at", "id");
CREATE INDEX "admin_audit_events_actor_id_occurred_at_idx" ON "admin_audit_events"("actor_id", "occurred_at");
CREATE INDEX "admin_audit_events_target_user_id_occurred_at_idx" ON "admin_audit_events"("target_user_id", "occurred_at");

CREATE TRIGGER admin_audit_events_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON "admin_audit_events"
FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_mutation();
