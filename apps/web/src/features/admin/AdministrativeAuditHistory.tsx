import { useEffect, useState } from "react";
import {
  Button,
  Card,
  EmptyState,
  ErrorState,
  LoadingState,
} from "../../components/ui";
import {
  getAdministrativeAuditEvents,
  type AdministrativeAuditEvent,
} from "../../services/admin";

export function AdministrativeAuditHistory() {
  const [events, setEvents] = useState<AdministrativeAuditEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [moreLoading, setMoreLoading] = useState(false);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [error, setError] = useState("");

  async function load(cursor?: string) {
    setLoading(!cursor);
    setMoreLoading(!!cursor);
    setError("");
    try {
      const result = await getAdministrativeAuditEvents(cursor);
      setEvents((current) =>
        cursor ? [...current, ...result.events] : result.events,
      );
      setNextCursor(result.nextCursor);
    } catch {
      setError("Administrative audit history could not be loaded.");
    } finally {
      setLoading(false);
      setMoreLoading(false);
    }
  }

  useEffect(() => {
    void load();
  }, []);

  return (
    <Card>
      <div className="border-b border-line px-5 py-5">
        <h2 className="font-semibold">Administrative access changes</h2>
        <p className="mt-1 text-sm text-muted">
          Role changes are recorded with their actor, target, and before/after
          values.
        </p>
      </div>
      {loading ? (
        <LoadingState />
      ) : error && events.length === 0 ? (
        <div className="p-5">
          <ErrorState message={error} />
        </div>
      ) : events.length === 0 ? (
        <EmptyState
          title="No administrative changes"
          description="Role changes will appear here after an administrator updates a user's roles."
        />
      ) : (
        <div className="divide-y divide-line">
          {events.map((event) => (
            <article key={event.id} className="space-y-2 p-5">
              <div className="flex flex-wrap justify-between gap-2">
                <h3 className="font-semibold">
                  {event.action.replaceAll("_", " ")}
                </h3>
                <time
                  className="text-xs text-muted"
                  dateTime={event.occurredAt}
                >
                  {new Date(event.occurredAt).toLocaleString()}
                </time>
              </div>
              <p className="text-sm">
                {event.actor.displayName} updated {event.targetUser.displayName}{" "}
                ({event.targetUser.email})
              </p>
              <dl className="grid gap-3 text-sm sm:grid-cols-2">
                <div>
                  <dt className="text-xs text-muted">Previous roles</dt>
                  <dd>{String(event.previousState.roles ?? "—")}</dd>
                </div>
                <div>
                  <dt className="text-xs text-muted">New roles</dt>
                  <dd>{String(event.newState.roles ?? "—")}</dd>
                </div>
              </dl>
            </article>
          ))}
        </div>
      )}
      {!loading && nextCursor && (
        <div className="space-y-3 border-t border-line p-4 text-center">
          {error && <ErrorState message={error} />}
          <Button disabled={moreLoading} onClick={() => void load(nextCursor)}>
            {moreLoading ? "Loading…" : "Load more administrative events"}
          </Button>
        </div>
      )}
    </Card>
  );
}
