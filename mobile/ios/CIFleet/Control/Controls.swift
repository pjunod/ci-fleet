import CIFleetKit
import SwiftUI

/// What a confirm sheet shows before a control is sent, and the requests its buttons make.
struct ConfirmSpec: Identifiable {
    struct Fact: Identifiable {
        let name: String
        let value: String
        var glyph: Glyph?
        var tone: Tone = .neutral
        var id: String { name }
    }

    /// A consequence worth its own row: what an approval overrides, what is not yet drained.
    struct Note: Identifiable {
        let glyph: Glyph
        let tone: Tone
        let title: String
        let detail: String
        var id: String { title }
    }

    /// One of several things to include, each ticked or not.
    struct Check: Identifiable {
        let id: String
        let title: String
        let detail: String
    }

    /// Something the person fills in besides the reason: who receives the role, how much room.
    struct Field: Identifiable {
        enum Kind {
            /// Typed. `numeric` puts up the number pad; `mono` sets identifiers in the monospaced face.
            case text(placeholder: String, mono: Bool = false, numeric: Bool = false)
            /// One of a few, drawn as the renderings' segmented control.
            case options([(value: String, title: String)])
        }

        let id: String
        let label: String
        let kind: Kind
        var initial = ""
    }

    /// What the collector's yes means for this control, in words: "Cordoned", and what that changes.
    struct Told {
        let title: String
        let detail: String
        var glyph: Glyph = .check
        var tone: Tone = .blue
    }

    struct Choice: Identifiable {
        enum Kind { case primary, caution, tonal, outline }

        let title: String
        var systemImage: String?
        var kind: Kind = .primary
        var needsReason = false
        /// The request for the reason typed; nil when what it would quote is no longer there.
        let make: @MainActor (String) -> ControlRequest?
        /// For a sheet with fields: the request for the reason and what was filled in, or what is
        /// wrong with it. Used instead of `make`.
        var fill: (@MainActor (String, [String: String]) throws(InputRefusal) -> ControlRequest)?
        var id: String { title }
    }

    let id = UUID()
    /// "Drain runner 61?"
    let title: String
    /// One paragraph on what the control does; backticks set identifiers in the monospaced face.
    let explanation: String
    var facts: [Fact] = []
    var notes: [Note] = []
    var fields: [Field] = []
    /// Drawn above the facts; `ticked` says which start ticked.
    var checks: [Check] = []
    var ticked: Set<String> = []
    /// The sheet as it reads with these ticked: what is ticked changes what is said and sent.
    var revise: (@MainActor (Set<String>) -> ConfirmSpec)?
    var reasonLabel = "Reason (optional, recorded in the audit log)"
    var reason = ""
    /// What the person gets back, under the reason.
    let footnote: String
    /// The first is drawn first and full width. Where the control cannot be undone, `keep` is the
    /// filled button and the control itself is drawn as a caution.
    var choices: [Choice]
    /// "Keep the run": the safe way out, drawn as the primary button.
    var keep: String?
    /// How this control's acceptance reads; nil words it from the record the collector returned.
    var told: (@MainActor (ControlOutcome) -> Told?)?
    /// A kept control whose outcome is unknown, opened again.
    var resuming: PendingControl?
}

/// The one control in progress and its sheet. Every control on every screen goes through `ask`.
@MainActor
@Observable
final class Controls {
    var sheet: ConfirmSpec?
    private(set) var runner: ControlRunner?
    /// What the runner in progress was asked to do, for the sheet's wording.
    private(set) var chosen: String?

    /// Puts a control's sheet up. A kept control opens as it was left: sent, with no answer.
    func ask(_ spec: ConfirmSpec, account: Account? = nil) {
        runner = nil
        chosen = spec.resuming?.request.title
        if let kept = spec.resuming, let account {
            runner = ControlRunner(request: kept.request, client: account.client, vault: account.vault,
                                   pending: account.pending, resuming: kept)
        }
        sheet = spec
    }

    /// The person chose: make the request and carry it through the machine.
    /// Returns what stops it from being sent, as a sentence, or nil when it went.
    func run(_ choice: ConfirmSpec.Choice, reason: String, values: [String: String] = [:], account: Account) -> String? {
        let reason = reason.trimmingCharacters(in: .whitespacesAndNewlines)
        let request: ControlRequest
        if let fill = choice.fill {
            do {
                request = try fill(reason, values.mapValues { $0.trimmingCharacters(in: .whitespacesAndNewlines) })
            } catch {
                return error.message
            }
        } else if let made = choice.make(reason) {
            request = made
        } else {
            return "What this would act on is no longer there. Close and read the screen again."
        }
        let runner = ControlRunner(request: request, client: account.client, vault: account.vault, pending: account.pending)
        self.runner = runner
        chosen = choice.title
        runner.send(.confirm)
        return nil
    }

    func close() {
        if let runner, case .confirming = runner.state { runner.send(.cancel) }
        sheet = nil
        runner = nil
        chosen = nil
    }
}

/// A control's button on a screen: pressing it puts up the sheet `spec` describes. The button is
/// live whether or not anyone is signed in; the sheet says what is missing.
struct ControlOffer: View {
    @Environment(Controls.self) private var controls
    @Environment(Account.self) private var account: Account?
    let title: String
    var systemImage: String?
    var kind: FleetButtonStyle.Kind = .tonal
    var height: CGFloat = 44
    let spec: @MainActor (Account) -> ConfirmSpec?

    var body: some View {
        ControlButton(title: title, systemImage: systemImage, kind: kind, height: height) {
            if let account, let spec = spec(account) { controls.ask(spec, account: account) }
        }
    }
}
