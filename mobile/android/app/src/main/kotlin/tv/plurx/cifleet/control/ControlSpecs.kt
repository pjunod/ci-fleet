package tv.plurx.cifleet.control

import tv.plurx.cifleet.core.control.ControlRequest
import tv.plurx.cifleet.core.control.Ledger
import tv.plurx.cifleet.core.control.PendingControl
import tv.plurx.cifleet.core.control.claim
import tv.plurx.cifleet.core.control.cordon
import tv.plurx.cifleet.core.control.handover
import tv.plurx.cifleet.core.control.revokeRole
import tv.plurx.cifleet.core.control.withdraw
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.Brief
import tv.plurx.cifleet.core.model.Claim
import tv.plurx.cifleet.core.model.ControllerRole
import tv.plurx.cifleet.core.model.array
import tv.plurx.cifleet.core.model.FleetRequest
import tv.plurx.cifleet.core.model.IncidentDetail
import tv.plurx.cifleet.core.model.RecoveryPlan
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.long
import tv.plurx.cifleet.core.model.state
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.fleet.glyph
import tv.plurx.cifleet.fleet.tone
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Tone

/**
 * The confirm sheet for each control: its question, what it does in the owner's terms, the facts
 * the collector has about its target now, and the request each button makes. The words are the iOS
 * app's (`ControlSpecs.swift`).
 */
object ControlSpecs {
    /** "operator · 10.0.2.2", and in orange what will make the collector refuse. */
    fun signedAs(account: Account): ConfirmSpec.Fact {
        val who = account.who ?: return ConfirmSpec.Fact("Signed as", "not signed in", tone = Tone.orange)
        val trouble = if (!who.canWrite) " · read-only" else if (who.addressAllowed == false) " · address not allowed" else ""
        return ConfirmSpec.Fact("Signed as", (account.signedAs ?: who.login) + trouble, tone = if (trouble.isEmpty()) Tone.neutral else Tone.orange)
    }

    private const val journaled = "You get an action ID and a journal entry. "

    private fun target(runner: Snapshot.Runner) = ConfirmSpec.Fact(
        "Target", listOf(runner.name, runner.alias ?: "", runner.vm ?: "").filter(String::isNotEmpty).joinToString(" · "),
    )

    private fun now(runner: Snapshot.Runner, probeAge: Long?): ConfirmSpec.Fact {
        val state = runner.state
        return ConfirmSpec.Fact("Now", state.label + (probeAge?.let { " · probe ${Span.text(it)} ago" } ?: ""), state.glyph, state.tone)
    }

    // Runners

    fun drain(runner: Snapshot.Runner, pool: Snapshot.Pool?, probeAge: Long?, account: Account): ConfirmSpec {
        val facts = mutableListOf(target(runner), now(runner, probeAge))
        val online = pool?.online
        val registered = pool?.registered
        if (pool != null && online != null && registered != null) {
            facts.add(ConfirmSpec.Fact("Pool after", "`${pool.name}` ${maxOf(0, online - if (runner.online == true) 1 else 0)} of $registered"))
        }
        facts.add(signedAs(account))
        return ConfirmSpec(
            title = "Drain ${runner.name}?",
            explanation = if (runner.kind == "incus") {
                "Writes the pause marker now, so the watchdog leaves the VM alone. The unit is stopped once the guest has " +
                    "no `ACTIONS-TASK` container and no runner child process."
            } else {
                "Writes the pause marker now. The runner unit is stopped once its current job is done."
            },
            facts = facts,
            footnote = journaled + "The runner reads requested until the owning tool confirms it stopped.",
            choices = listOf(
                ConfirmSpec.Choice("Request drain", FleetIcon.drain) {
                    ControlRequest.control("drain", runner.name, it, title = "Drain ${runner.name}")
                },
            ),
        )
    }

    fun resume(runner: Snapshot.Runner, probeAge: Long?, account: Account): ConfirmSpec {
        val cancelling = runner.draining == true
        return ConfirmSpec(
            title = if (cancelling) "Cancel the drain of ${runner.name}?" else "Resume ${runner.name}?",
            explanation = if (cancelling) {
                "Removes the marker. The runner keeps taking jobs; nothing is restarted."
            } else {
                "Removes the pause marker and starts the runner unit. Its own start conditions still apply: a hold on " +
                    "the unit keeps it stopped, and the receipt says so."
            },
            facts = listOf(target(runner), now(runner, probeAge), signedAs(account)),
            footnote = journaled + "The runner reads paused until its owner reports the marker gone.",
            choices = listOf(
                ConfirmSpec.Choice(if (cancelling) "Request resume (cancel drain)" else "Request resume", FleetIcon.play) {
                    ControlRequest.control("resume", runner.name, it, title = "Resume ${runner.name}")
                },
            ),
        )
    }

    /** The unguarded start of a stopped VM that its host offers. */
    fun startVM(vm: String, runner: Snapshot.Runner?, account: Account): ConfirmSpec {
        val facts = mutableListOf(
            ConfirmSpec.Fact("Target", listOf(runner?.name ?: "", runner?.alias ?: "", vm).filter(String::isNotEmpty).joinToString(" · ")),
        )
        if (runner != null) {
            facts.add(
                ConfirmSpec.Fact(
                    "Now", listOf("offline", runner.offlineReason ?: "").filter(String::isNotEmpty).joinToString(" · "),
                    Glyph.slashed, Tone.orange,
                ),
            )
            runner.startDeferred?.let { deferred ->
                facts.add(
                    ConfirmSpec.Fact(
                        "Watchdog",
                        "declined" + (deferred.at?.let { " ${Format.clock(it)}" } ?: "") + (deferred.reason?.let { ": $it" } ?: ""),
                        tone = Tone.orange,
                    ),
                )
            }
        }
        facts.add(signedAs(account))
        return ConfirmSpec(
            title = "Start VM $vm?",
            explanation = "Asks the host's watchdog to boot the stopped VM. This control is unguarded: no plan checks its " +
                "preconditions, and the watchdog may decline again for the reason it gave.",
            facts = facts,
            footnote = journaled + "A receipt from the watchdog is not the runner online, and the runner online is not a job picked up.",
            choices = listOf(
                ConfirmSpec.Choice("Request start", FleetIcon.play) { ControlRequest.control("start_vm", vm, it, title = "Start VM $vm") },
            ),
        )
    }

    /** What `/api/attention` offers on an item: today a VM start. */
    fun offered(control: Attention.Control, snapshot: Snapshot?, account: Account): ConfirmSpec? {
        if (control.action != "start_vm") return null
        return startVM(control.target, snapshot?.runners?.firstOrNull { it.name == control.runner }, account)
    }

    /**
     * A guarded start. The request quotes the plan as it reads when the button is pressed, so the
     * collector acts only if nothing changed since.
     */
    fun guardedStart(plan: IncidentDetail.Plan, current: () -> RecoveryPlan?, clock: Clock, account: Account): ConfirmSpec {
        val read = current()
        val name = plan.name ?: plan.resourceID
        val refusals = (read?.refusals ?: emptyList()).mapNotNull { it.string }
        return ConfirmSpec(
            title = "Start $name?",
            explanation = read?.effect ?: "The plan could not be read, so there is nothing to start.",
            facts = listOf(
                ConfirmSpec.Fact("Plan", read?.let { "current for ${clock.until(it.validUntil)}" } ?: "not read", tone = if (read == null) Tone.orange else Tone.neutral),
                ConfirmSpec.Fact("Policy", read?.mode ?: "unknown"),
                ConfirmSpec.Fact("Refusals", if (refusals.isEmpty()) "none" else refusals.joinToString(", "), tone = if (refusals.isEmpty()) Tone.neutral else Tone.orange),
                signedAs(account),
            ),
            reasonLabel = "Reason (required, journaled with the start)",
            footnote = journaled + "The collector acts only if the plan is unchanged when your request arrives; a receipt is not recovery.",
            choices = listOf(
                ConfirmSpec.Choice("Request guarded start", FleetIcon.play, needsReason = true) { reason ->
                    current()?.let { ControlRequest.recovery(plan.resourceID, it, reason, title = "Start $name") }
                },
            ),
        )
    }

    // Runs

    fun cancelRun(job: Attention.Job, account: Account): ConfirmSpec? {
        val run = job.runID ?: return null
        return ConfirmSpec(
            title = "Cancel run $run?",
            explanation = "Asks the forge to cancel the run and every job in it, waiting or running. It cannot be undone; " +
                "the run has to be started again.",
            facts = listOf(
                ConfirmSpec.Fact("Run", listOf(Format.shortRepo(job.repo), job.pr ?: "", "run $run").filter(String::isNotEmpty).joinToString(" · ")),
                ConfirmSpec.Fact("This job", job.name),
                signedAs(account),
            ),
            footnote = journaled + "The forge's answer is the outcome; the jobs leave the queue on the next poll.",
            choices = listOf(
                ConfirmSpec.Choice("Cancel the run", kind = ButtonKind.caution) {
                    ControlRequest.control("cancel_run", run.toString(), it, repo = job.repo, title = "Cancel run $run")
                },
            ),
            keep = "Keep the run",
        )
    }

    // Coordination

    /**
     * One sheet for a request's three decisions (png/AndroidRequest.png). Where approving would
     * override a live hold, waiting for that hold to end is the filled button and approving is the
     * caution.
     *
     * @param undrained runners on the request's hosts whose drain is requested and not confirmed.
     * @param facts whether the sheet repeats the request's own facts; the request screen shows them behind it.
     */
    fun decide(
        request: FleetRequest,
        clock: Clock,
        account: Account,
        undrained: List<Snapshot.Runner> = emptyList(),
        running: (Snapshot.Runner) -> Snapshot.Job? = { null },
        facts: Boolean = true,
    ): ConfirmSpec {
        val who = Format.holder(request.requester)
        val conflicts = request.conflicts ?: emptyList()
        val ttl = request.detail["intent"]["ttl"].long?.let { Span.text(it) }
        fun decision(verb: String, title: String): (String) -> ControlRequest? =
            { ControlRequest.decision(verb, request.id, it, account.device, title) }
        val approve = ConfirmSpec.Choice(
            if (conflicts.isEmpty()) "Approve" else "Approve now", kind = if (conflicts.isEmpty()) ButtonKind.primary else ButtonKind.caution,
            needsReason = true, make = decision("approve", "Approve the request"),
        )
        // It waits for every hold in its way, so for the last of them to end.
        val last = conflicts.mapNotNull { it.expiresAt }.maxOrNull()
        val holds = if (conflicts.all { it.kind == "host" }) "claim" else "hold"
        val queue = ConfirmSpec.Choice(
            if (conflicts.isEmpty()) "Queue" else "Queue until the $holds${if (conflicts.size == 1) " ends" else "s end"} (${clock.until(last)})",
            kind = if (conflicts.isEmpty()) ButtonKind.tonal else ButtonKind.primary, needsReason = true,
            make = decision("queue", "Queue the request"),
        )
        val deny = ConfirmSpec.Choice("Deny", kind = ButtonKind.outline, needsReason = true, make = decision("deny", "Deny the request"))
        val question = request.kind == "question"
        return ConfirmSpec(
            title = if (question) "Answer this question?" else "Approve this change?",
            explanation = if (question) {
                "${request.summary ?: ""} Asked by $who. The decision and its reason are the answer."
            } else {
                "The ledger admits it under the requester, $who." + (ttl?.let { " Its $it starts at admission" } ?: "") +
                    if (conflicts.isEmpty()) (if (ttl == null) "" else ".") else (if (ttl == null) " The" else ", and the") + " hold it overrides is recorded."
            },
            facts = if (!facts) {
                emptyList()
            } else {
                listOf(
                    ConfirmSpec.Fact("Request", "`${request.id.take(8)}` · ${request.state} ${clock.since(request.createdAt)}"),
                    ConfirmSpec.Fact("Resources", (request.resources ?: emptyList()).joinToString(" ") { "`$it`" }),
                    signedAs(account),
                ).filter { it.value.isNotEmpty() }
            },
            notes = conflicts.map {
                ConfirmSpec.Note(
                    Glyph.diamond, Tone.orange, "Overrides ${if (it.kind == "host") "claim" else "hold"} `${Format.shortClaim(it.id)}`",
                    "Approval ends the record, not the running work. What ${Format.holder(it.holder)} runs there keeps running until someone stops it.",
                )
            } + undrained.map { runner ->
                val job = running(runner)
                ConfirmSpec.Note(
                    Glyph.dashedRing, Tone.violet, "${runner.name} is not drained",
                    "Drain requested" + (runner.pause?.at?.let { " ${Format.clock(it)}" } ?: "") + ", not confirmed stopped." +
                        (job?.let { " ${listOf(Format.shortRepo(it.repo), it.pr ?: "").filter(String::isNotEmpty).joinToString(" ")} is still running there." } ?: ""),
                )
            },
            reasonLabel = "Reason (required, journaled with the decision)",
            footnote = "Decided as ${account.who?.login ?: "you"}, harness human, session ${account.device.session}. " +
                "The requester sees the decision and this reason.",
            choices = if (conflicts.isEmpty()) listOf(approve, queue, deny) else listOf(queue, approve, deny),
        )
    }

    fun release(claim: Claim, clock: Clock, account: Account): ConfirmSpec {
        val short = Format.shortClaim(claim.id)
        val intent = claim.kind != "host"
        val cordon = intent && (claim.purpose ?: "").lowercase().startsWith("cordon:")
        // Its own holder ends it; anyone else of the same login ends it with force and a reason.
        val own = claim.holder?.session == account.device.session
        val what = if (cordon) "the cordon" else if (intent) "the change" else "the claim"
        return ConfirmSpec(
            title = if (cordon) "Cancel cordon $short?" else if (intent) "Close change $short?" else "Release claim $short?",
            explanation = (
                if (intent) "Ends the record in the ledger, so the host takes claims again. "
                else "Ends the record in the ledger, so the host's room is offered again. "
                ) + (
                if (own) "It stops nothing that is running there."
                else "It does not stop what ${Format.holder(claim.holder)} is running there."
                ),
            facts = listOf(
                ConfirmSpec.Fact("Holder", Format.holder(claim.holder) + if (own) " · this device" else ""),
                ConfirmSpec.Fact(
                    "For",
                    listOf(
                        claim.purpose ?: "", (claim.resources ?: emptyList()).joinToString(" ") { "`$it`" },
                        Format.need(claim.need?.memoryMiB, claim.need?.cpus),
                    ).filter(String::isNotEmpty).joinToString(" · "),
                ),
                ConfirmSpec.Fact("Ends on its own", "in ${clock.until(claim.expiresAt)}"),
                signedAs(account),
            ),
            reasonLabel = if (own) "Reason (optional, recorded in the journal)" else "Reason (required: this device is not the session that holds it)",
            footnote = if (own) "The ledger records who ended it and when." else "The ledger records who ended it, that it was forced, and this reason.",
            choices = listOf(
                ConfirmSpec.Choice(
                    if (cordon) "Cancel the cordon" else if (intent) "Close the change" else "Release the claim",
                    kind = ButtonKind.caution, needsReason = !own,
                ) {
                    ControlRequest.release(
                        claim.id, intent = intent, heldBy = claim.holder?.session, reason = it, device = account.device,
                        title = if (cordon) "Cancel cordon $short" else if (intent) "Close change $short" else "Release claim $short",
                    )
                },
            ),
            keep = "Keep $what",
        )
    }

    // Cordon

    private val terms = listOf("3600" to "1 h", "14400" to "4 h", "43200" to "12 h")

    /** Cordon a host. What is in its way now decides whether it holds the host at once or waits. */
    fun cordon(host: String, holds: List<Claim>, waiting: List<FleetRequest>, runners: Int, account: Account): ConfirmSpec {
        val resource = "host:$host"
        // A disruptive change conflicts with every hold on the host, and with a change waiting for it.
        val behind = holds.count { (it.resources ?: emptyList()).contains(resource) } +
            waiting.count { (it.resources ?: emptyList()).contains(resource) }
        return ConfirmSpec(
            title = "Cordon $host?",
            explanation = "Declares a disruptive change on `$resource` that closes the host to new claims. " +
                (
                    if (behind == 0) "Nothing holds the host, so it is admitted at once. "
                    else "$behind ${if (behind == 1) "hold is" else "holds are"} in its way, so it waits in the controller inbox, " +
                        "up to 12 h, and is admitted when ${if (behind == 1) "it ends" else "they end"}. "
                    ) +
                "It stops no job" + (if (runners > 0) "; drain the host's runners separately." else "."),
            facts = listOf(
                ConfirmSpec.Fact("Target", "`$resource`"),
                ConfirmSpec.Fact(
                    "In its way", if (behind == 0) "nothing" else "$behind ${if (behind == 1) "hold" else "holds"}",
                    if (behind == 0) null else Glyph.diamond, if (behind == 0) Tone.neutral else Tone.orange,
                ),
                signedAs(account),
            ),
            fields = listOf(ConfirmSpec.Field("ttl", "Cordon for", ConfirmSpec.Field.Kind.Options(terms), "14400")),
            reasonLabel = "Why (required: the cordon's summary reads “Cordon: <this>”)",
            footnote = "Held as ${account.who?.login ?: "you"}, harness human, session ${account.device.session}. " +
                "Cancel it here or under Maintenance.",
            choices = listOf(
                ConfirmSpec.Choice("Cordon $host", FleetIcon.lock, needsReason = true, fill = { reason, values ->
                    ControlRequest.cordon(host, values["ttl"]?.toLongOrNull() ?: 0L, reason, account.device)
                }),
            ),
            told = { outcome ->
                if (outcome.record["state"].string == "pending") {
                    ConfirmSpec.Told(
                        "Cordon queued",
                        "The collector says: ${outcome.result ?: "it overlaps active holds"}. It waits in the " +
                            "controller inbox and holds $host once they end, or once the controller or a person approves it.",
                        Glyph.dashedRing, Tone.violet,
                    )
                } else {
                    val until = outcome.record["expires_at"].long?.let { " until ${Format.clock(it)}" } ?: ""
                    ConfirmSpec.Told("Cordoned", "$host takes no new claim$until. No job was stopped.")
                }
            },
        )
    }

    /** A cordon that waits in the inbox, taken back by the device that filed it. */
    fun withdrawCordon(request: FleetRequest, host: String, clock: Clock, account: Account): ConfirmSpec = ConfirmSpec(
        title = "Withdraw the cordon of $host?",
        explanation = "Takes the waiting change out of the controller inbox; it will not be admitted. Nothing holds " +
            "$host for it yet.",
        facts = listOf(
            ConfirmSpec.Fact("Request", "`${request.id.take(8)}` · ${request.state} ${clock.since(request.createdAt)}"),
            ConfirmSpec.Fact("Filed by", Format.holder(request.requester)),
            signedAs(account),
        ),
        reasonLabel = "Reason (optional, recorded on the request)",
        footnote = "Only the session that filed it may withdraw it; this device is ${account.device.session}.",
        choices = listOf(
            ConfirmSpec.Choice("Withdraw", kind = ButtonKind.caution) {
                ControlRequest.withdraw(request.id, it, account.device, "Withdraw the cordon of $host")
            },
        ),
        keep = "Keep it waiting",
        told = { ConfirmSpec.Told("Withdrawn", "The cordon of $host is out of the inbox and will not be admitted.") },
    )

    // The controller role

    fun handover(role: ControllerRole, clock: Clock, account: Account): ConfirmSpec {
        val harnesses = Ledger.harnesses.map { it to it }
        val grace = role.timeout?.let { Span.text(it) } ?: "its timeout"
        return ConfirmSpec(
            title = "Hand over the controller role?",
            explanation = "Moves the role from ${Format.holder(role.holder)} to the session you name. That session must " +
                "heartbeat within $grace or the role lapses. Open requests stay in the inbox.",
            facts = listOf(
                ConfirmSpec.Fact("Held by", Format.holder(role.holder)),
                ConfirmSpec.Fact("Lapses in", clock.until(role.lapsesAt)),
                signedAs(account),
            ),
            fields = listOf(
                ConfirmSpec.Field("session", "To session", ConfirmSpec.Field.Kind.Text("the receiving session's ID", mono = true)),
                ConfirmSpec.Field("harness", "To harness", ConfirmSpec.Field.Kind.Options(harnesses), "claude"),
                ConfirmSpec.Field(
                    "login", "To login (optional: yours when empty)",
                    ConfirmSpec.Field.Kind.Text(account.who?.login ?: "your login", mono = true),
                ),
            ),
            reasonLabel = "Reason (optional, recorded in the journal)",
            footnote = "Handed over as ${account.who?.login ?: "you"}, harness human, session ${account.device.session}. " +
                "The journal ends this tenure and opens the next.",
            choices = listOf(
                ConfirmSpec.Choice("Hand over", fill = { reason, values ->
                    ControlRequest.handover(
                        toSession = values["session"] ?: "", harness = values["harness"] ?: "", login = values["login"] ?: "",
                        current = role.holder, signedIn = account.who?.login, reason = reason, device = account.device,
                    )
                }),
            ),
            told = { outcome ->
                val holder = outcome.record["holder"]
                val who = listOfNotNull(holder["harness"].string, holder["session"].string?.let(Format::shortSession)).joinToString(" · ")
                ConfirmSpec.Told(
                    "Handed over",
                    "The role is held by ${who.ifEmpty { "the session named" }}" +
                        (outcome.record["epoch"].long?.let { ", epoch $it" } ?: "") +
                        ". It lapses unless that session heartbeats within $grace.",
                )
            },
        )
    }

    fun revoke(role: ControllerRole, open: Int, clock: Clock, account: Account): ConfirmSpec = ConfirmSpec(
        title = "Revoke the controller role?",
        explanation = "Ends the tenure of ${Format.holder(role.holder)} now. The role stays vacant until a session takes " +
            "it; ${if (open == 0) "requests filed meanwhile wait" else "the $open open ${if (open == 1) "request waits" else "requests wait"}"} " +
            "for a person.",
        facts = listOf(
            ConfirmSpec.Fact("Held by", Format.holder(role.holder)),
            ConfirmSpec.Fact("Held for", clock.since(role.takenAt)),
            ConfirmSpec.Fact("Heartbeat", "${clock.since(role.heartbeatAt)} ago"),
            signedAs(account),
        ),
        reasonLabel = "Reason (required, recorded in the journal)",
        footnote = "Revoked as ${account.who?.login ?: "you"}, harness human, session ${account.device.session}. " +
            "It does not stop what that session is doing.",
        choices = listOf(
            ConfirmSpec.Choice("Revoke the role", kind = ButtonKind.caution, needsReason = true) {
                ControlRequest.revokeRole(it, account.device)
            },
        ),
        keep = "Keep the role held",
        told = {
            ConfirmSpec.Told(
                "Role vacant",
                "The tenure is ended. Requests wait until a session takes the role, or a person decides them here.",
            )
        },
    )

    // A host claim

    private val spans = listOf("1800" to "30 min", "3600" to "1 h", "7200" to "2 h", "14400" to "4 h")

    /** Ask for room on a host for work outside CI, held by this device as a person. */
    fun claim(brief: Brief, account: Account): ConfirmSpec {
        val open = brief.hosts.filter { it.blocked.string == null && it.leftMemory != null }
        val hosts = listOf("" to "Best fit") + open.map { it.host to it.host }
        val most = open.maxByOrNull { it.leftMemory ?: 0L }
        return ConfirmSpec(
            title = "Request a host claim?",
            explanation = "Asks the ledger for memory and CPUs on a host for work outside CI. Admission counts what each host " +
                "has already promised; best fit takes the host with the most memory left. Nothing is started for you.",
            facts = listOf(
                ConfirmSpec.Fact(
                    "Most room",
                    most?.let { "`${it.host}` ${Format.gib(maxOf(0L, it.leftMemory ?: 0L))}" + (it.leftCPUs?.let { cpus -> " · ${maxOf(0L, cpus)} CPU" } ?: "") }
                        ?: "no host takes a claim now",
                    tone = if (most == null) Tone.orange else Tone.neutral,
                ),
                signedAs(account),
            ),
            fields = listOf(
                ConfirmSpec.Field("host", "Host", ConfirmSpec.Field.Kind.Options(hosts)),
                ConfirmSpec.Field("memory", "Memory, GiB", ConfirmSpec.Field.Kind.Text("8", numeric = true), "8"),
                ConfirmSpec.Field("cpus", "CPUs", ConfirmSpec.Field.Kind.Text("4", numeric = true), "4"),
                ConfirmSpec.Field("ttl", "For", ConfirmSpec.Field.Kind.Options(spans), "3600"),
            ),
            reasonLabel = "Purpose (required, recorded in the ledger)",
            footnote = "Held as ${account.who?.login ?: "you"}, harness human, session ${account.device.session}. " +
                "It ends on its own; release it under Maintenance when the work is done.",
            choices = listOf(
                ConfirmSpec.Choice("Request claim", needsReason = true, fill = { purpose, values ->
                    ControlRequest.claim(
                        host = (values["host"] ?: "").ifEmpty { null }, memoryGiB = values["memory"] ?: "",
                        cpus = values["cpus"] ?: "", ttl = values["ttl"]?.toLongOrNull() ?: 0L, purpose = purpose, device = account.device,
                    )
                }),
            ),
            told = { outcome ->
                val host = outcome.record["resources"].array?.firstOrNull().string?.replace("host:", "")
                val need = outcome.record["need"]
                ConfirmSpec.Told(
                    "Granted" + (host?.let { " on $it" } ?: ""),
                    listOf(
                        Format.need(need["memory_mib"].long, need["cpus"].long),
                        outcome.record["expires_at"].long?.let { "held until ${Format.clock(it)}" } ?: "",
                        "claim ${Format.shortClaim(outcome.record["id"].string ?: "")}",
                    ).filter(String::isNotEmpty).joinToString(" · ") + ". The room is yours; nothing was started.",
                )
            },
        )
    }

    /** A control kept from before whose answer never arrived. */
    fun unanswered(kept: PendingControl): ConfirmSpec =
        ConfirmSpec(title = kept.request.title, explanation = "", footnote = "", choices = emptyList(), resuming = kept)
}
