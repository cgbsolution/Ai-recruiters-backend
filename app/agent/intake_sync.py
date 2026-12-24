"""Email intake: read every connected mailbox for new client requirements,
every 5 minutes (app.ops.intake). It only reads and files; people approve."""
import inngest

from app.agent.client import inngest_client
from app.agent.common import run_db
from app.ops import intake


@inngest_client.create_function(
    fn_id="intake-sync",
    name="Intake · read client requirements",
    trigger=inngest.TriggerCron(cron="*/5 * * * *"),
    concurrency=[inngest.Concurrency(limit=1)],
    retries=0,
)
async def intake_sync(ctx: inngest.Context) -> dict:
    ids = await ctx.step.run("mailboxes", run_db, intake.due_mailboxes)
    out = {}
    for mailbox_id in ids:
        out[str(mailbox_id)] = await ctx.step.run(f"mailbox-{mailbox_id}", intake.sync_mailbox, mailbox_id)
    return out
