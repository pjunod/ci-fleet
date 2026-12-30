import CIFleetKit
import SwiftUI

/// The sheet every control goes through (png/IOSConfirmSheet.png): what it will do, to what, as whom,
/// and then, in the same place, what the collector answered. Nothing is sent before a button here is
/// pressed, and the token is read only then.
struct ConfirmSheet: View {
    @Environment(Fleet.self) private var fleet: Fleet?
    @Environment(Controls.self) private var controls
    @Environment(Navigator.self) private var navigator
    /// The sheet as it was asked for.
    let asking: ConfirmSpec
    let account: Account
    @State private var ticked: Set<String>
    /// As it reads with what is ticked now.
    private var spec: ConfirmSpec { asking.revise?(ticked) ?? asking }
    @State private var reason: String
    @State private var missing: String?
    @State private var values: [String: String]
    /// What is wrong with a field, said above the fields.
    @State private var invalid: String?
    @State private var height: CGFloat = 520
    @FocusState private var typing: Bool

    init(spec: ConfirmSpec, account: Account) {
        asking = spec
        self.account = account
        _ticked = State(initialValue: spec.ticked)
        _reason = State(initialValue: spec.reason)
        _values = State(initialValue: Dictionary(uniqueKeysWithValues: spec.fields.map { ($0.id, $0.initial) }))
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                header
                switch controls.runner?.state ?? .confirming {
                case .confirming, .cancelled:
                    form(busy: nil)
                case .authorizing:
                    form(busy: "Waiting for you to confirm it is you.")
                case .sending(let attempt):
                    form(busy: attempt == 1 ? "Sending."
                        : "Sending again with the same request ID (attempt \(attempt) of \(ControlMachine.lastAttempt(attempt))).")
                case .waitingToRetry(let attempt):
                    form(busy: "No answer. Attempt \(attempt + 1) of \(ControlMachine.lastAttempt(attempt)) goes with the same request ID, "
                        + "so it cannot be carried out twice.")
                case .identifying:
                    form(busy: "The collector refused. Asking it why.")
                case .accepted(let outcome):
                    accepted(outcome)
                case .refused(let refusal):
                    refused(refusal)
                case .unknown(let attempts, let doubt):
                    unknown(attempts: attempts, doubt)
                }
            }
            .padding(.top, 18)
            .padding(.bottom, 8)
            .onGeometryChange(for: CGFloat.self) { $0.size.height } action: { height = $0 }
        }
        .scrollBounceBehavior(.basedOnSize)
        .scrollDismissesKeyboard(.interactively)
        .foregroundStyle(Palette.text)
        .presentationDetents([.height(height)])
        .presentationDragIndicator(.visible)
        .presentationBackground(Palette.bar)
        .presentationCornerRadius(14)
        .interactiveDismissDisabled(inProgress)
        .onChange(of: controls.runner?.state) { _, state in
            // A journaled control has a screen of its own: the sheet gives way to it.
            if case .accepted(let outcome)? = state, let action = outcome.actionID {
                account.refreshUnanswered()
                controls.close()
                navigator.push(.action(action))
            } else if state != nil {
                account.refreshUnanswered()
            }
            // The screen behind shows what changed, or what the refusal was about.
            switch state {
            case .accepted?, .refused?: Task { await fleet?.refreshWatched() }
            default: break
            }
        }
    }

    private var asked: String {
        switch controls.runner?.state {
        case nil, .confirming, .cancelled: spec.title
        default: controls.runner?.request.title ?? spec.title
        }
    }

    private var inProgress: Bool {
        switch controls.runner?.state {
        case .authorizing, .sending, .waitingToRetry, .identifying: true
        default: false
        }
    }

    private var header: some View {
        HStack(alignment: .center) {
            // The question while it is one; once sent, what was sent.
            Text(asked).fleetFont(.sheetTitle, weight: .bold).accessibilityAddTraits(.isHeader)
            Spacer(minLength: 8)
            Button {
                controls.close()
            } label: {
                Image(systemName: "xmark").font(.system(size: 17, weight: .medium)).foregroundStyle(Palette.secondary)
                    .frame(width: 44, height: 44)
            }
            .accessibilityLabel("Close")
            .disabled(inProgress)
        }
        .padding(.leading, 16)
        .padding(.trailing, 6)
    }

    // MARK: - Before it is sent

    @ViewBuilder
    private func form(busy: String?) -> some View {
        if !spec.explanation.isEmpty {
            CodeText(spec.explanation, style: .link).foregroundStyle(Palette.secondary).lineSpacing(3)
                .padding(.horizontal, 16).padding(.top, 2).padding(.bottom, 14)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        ForEach(spec.checks) { check in
            checkRow(check, locked: busy != nil)
        }
        Hairline()
        ForEach(spec.facts) { fact in
            HStack(alignment: .firstTextBaseline, spacing: 16) {
                Text(fact.name).foregroundStyle(Palette.secondary)
                Spacer(minLength: 0)
                if let glyph = fact.glyph {
                    HStack(spacing: 6) {
                        GlyphMark(glyph: glyph, tone: fact.tone, size: 12)
                        Text(fact.value).fleetFont(.detail, weight: .medium).foregroundStyle(fact.tone.text)
                    }
                    .accessibilityElement(children: .ignore)
                    .accessibilityLabel("\(fact.value), \(glyph.spoken)")
                } else {
                    // One line as rendered; a long value is set a little smaller before it wraps.
                    ViewThatFits(in: .horizontal) {
                        CodeText(fact.value, style: .link).lineLimit(1).fixedSize()
                        CodeText(fact.value, style: .detail).lineLimit(1).fixedSize()
                        CodeText(fact.value, style: .link).multilineTextAlignment(.trailing)
                    }
                        .foregroundStyle(fact.tone == .neutral ? Palette.text : fact.tone.text)
                }
            }
            .fleetFont(.link)
            .padding(.horizontal, 16)
            .padding(.vertical, 11)
            .accessibilityElement(children: .combine)
            Hairline()
        }
        ForEach(spec.notes) { note in
            HStack(alignment: .top, spacing: 12) {
                GlyphMark(glyph: note.glyph, tone: note.tone).frame(width: 18).padding(.top, 4)
                VStack(alignment: .leading, spacing: 2) {
                    CodeText(note.title, style: .rowTitle, weight: .medium)
                    Text(note.detail).fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
            .frame(maxWidth: .infinity, alignment: .leading)
            .accessibilityElement(children: .combine)
            Hairline()
        }
        if account.who == nil {
            signInNote
        } else {
            fields
            VStack(alignment: .leading, spacing: 6) {
                Text(missing ?? spec.reasonLabel).fleetFont(.caption)
                    .foregroundStyle(missing == nil ? Palette.secondary : Palette.orangeText)
                TextField("", text: $reason)
                    .font(.system(size: 16))
                    .focused($typing)
                    .submitLabel(.done)
                    .padding(.horizontal, 12)
                    .frame(height: 46)
                    .background(Palette.canvas, in: RoundedRectangle(cornerRadius: 10))
                    .overlay(RoundedRectangle(cornerRadius: 10).stroke(missing == nil ? Palette.outline : Palette.orange, lineWidth: 1))
                    .onChange(of: reason) { missing = nil }
                    .accessibilityLabel(spec.reasonLabel)
                    .accessibilityIdentifier("confirm.reason")
            }
            .padding(.horizontal, 16)
            .padding(.top, 12)
            .padding(.bottom, 4)
            HStack(alignment: .top, spacing: 10) {
                GlyphMark(glyph: .dashedRing, tone: .violet, size: 12).padding(.top, 3)
                Text(spec.footnote).fleetFont(.detail).foregroundStyle(Palette.secondary)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
            .frame(maxWidth: .infinity, alignment: .leading)
            if let busy {
                HStack(spacing: 10) {
                    ProgressView().tint(Palette.violet)
                    Text(busy).fleetFont(.detail).foregroundStyle(Palette.violetText)
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 14)
                .frame(maxWidth: .infinity, alignment: .leading)
                .accessibilityElement(children: .combine)
                .accessibilityIdentifier("confirm.progress")
            } else {
                buttons
            }
        }
    }

    private func checkRow(_ check: ConfirmSpec.Check, locked: Bool) -> some View {
        let on = ticked.contains(check.id)
        return Button {
            ticked.formSymmetricDifference([check.id])
            missing = nil
        } label: {
            HStack(spacing: 12) {
                Image(systemName: on ? "checkmark.square.fill" : "square")
                    .font(.system(size: 20))
                    .foregroundStyle(on ? Palette.blue : Palette.tertiary)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 1) {
                    Text(check.title).fleetFont(.link)
                    Text(check.detail).fleetFont(.caption).foregroundStyle(Palette.secondary)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 16)
            .frame(minHeight: 46)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(locked)
        .accessibilityAddTraits(on ? [.isSelected] : [])
        .accessibilityIdentifier("confirm.check.\(check.id)")
    }

    /// What the control needs besides a reason, each under its label.
    @ViewBuilder
    private var fields: some View {
        if let invalid {
            Text(invalid).fleetFont(.caption).foregroundStyle(Palette.orangeText)
                .padding(.horizontal, 16).padding(.top, 12)
                .accessibilityIdentifier("confirm.invalid")
        }
        ForEach(spec.fields) { field in
            let value = Binding(get: { values[field.id] ?? "" }, set: { values[field.id] = $0; invalid = nil })
            VStack(alignment: .leading, spacing: 6) {
                Text(field.label).fleetFont(.caption).foregroundStyle(Palette.secondary)
                switch field.kind {
                case .text(let placeholder, let mono, let numeric):
                    TextField("", text: value, prompt: Text(placeholder).foregroundStyle(Palette.tertiary))
                        .font(.system(size: 16, design: mono ? .monospaced : .default))
                        .keyboardType(numeric ? .decimalPad : .asciiCapable)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .submitLabel(.done)
                        .padding(.horizontal, 12)
                        .frame(height: 46)
                        .background(Palette.canvas, in: RoundedRectangle(cornerRadius: 10))
                        .overlay(RoundedRectangle(cornerRadius: 10).stroke(Palette.outline, lineWidth: 1))
                        .accessibilityLabel(field.label)
                        .accessibilityIdentifier("confirm.field.\(field.id)")
                case .options(let options):
                    SegmentBar(options: options, selection: value)
                        .padding(.horizontal, -16).padding(.vertical, -4)
                        .accessibilityIdentifier("confirm.field.\(field.id)")
                }
            }
            .padding(.horizontal, 16)
            .padding(.top, 12)
        }
    }

    private var signInNote: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top, spacing: 10) {
                GlyphMark(glyph: .triangle, tone: .orange, size: 12).padding(.top, 3)
                Text("Controls are signed with your own Forgejo token. This device keeps none for this collector.")
                    .fleetFont(.detail).foregroundStyle(Palette.secondary)
            }
            SheetButton(title: "Sign in", kind: .primary) {
                controls.close()
                navigator.open(Deeplink(destination: .more))
            }
            SheetButton(title: "Cancel", kind: .plain) { controls.close() }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
    }

    @ViewBuilder
    private var buttons: some View {
        VStack(spacing: 8) {
            if let keep = spec.keep {
                SheetButton(title: keep, kind: .primary) { controls.close() }
            }
            if let first = spec.choices.first {
                choiceButton(first, kind: spec.keep == nil ? first.kind : .caution)
            }
            let rest = Array(spec.choices.dropFirst())
            if !rest.isEmpty {
                HStack(spacing: 8) {
                    ForEach(rest) { choiceButton($0, kind: $0.kind) }
                }
            }
            if spec.keep == nil {
                SheetButton(title: "Cancel", kind: .plain, height: 44) { controls.close() }
            }
        }
        .padding(.horizontal, 16)
        .padding(.top, 4)
    }

    private func choiceButton(_ choice: ConfirmSpec.Choice, kind: ConfirmSpec.Choice.Kind) -> some View {
        SheetButton(title: choice.title, systemImage: choice.systemImage, kind: SheetButton.Kind(kind)) {
            if choice.needsReason, reason.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                missing = "A reason is required for this; it is recorded with it."
                typing = true
                return
            }
            missing = nil
            typing = false
            let stopped = controls.run(choice, reason: reason, values: values, account: account)
            if spec.fields.isEmpty { missing = stopped } else { invalid = stopped }
        }
        .accessibilityIdentifier("confirm.choice.\(choice.title)")
    }

    // MARK: - What the collector answered

    @ViewBuilder
    private func accepted(_ outcome: ControlOutcome) -> some View {
        let again = outcome.replayed ? "The collector had this request already and did not carry it out again." : ""
        if let told = spec.told?(outcome) {
            Answer(glyph: told.glyph, tone: told.tone, title: told.title,
                   detail: [again, told.detail].filter { !$0.isEmpty }.joined(separator: " "))
        } else {
            let state = outcome.record?["state"]?.string
            Answer(glyph: .check, tone: .blue, title: state.map { $0.prefix(1).uppercased() + $0.dropFirst() } ?? "Recorded",
                   detail: [again, outcome.result ?? "", decided(outcome.record), overrode(outcome.record)]
                       .filter { !$0.isEmpty }.joined(separator: " "))
        }
        SheetButton(title: "Done", kind: .primary) { controls.close() }.padding(.horizontal, 16)
    }

    /// "Decided by operator as a person, harness human." from the record the collector returned.
    private func decided(_ record: JSONValue?) -> String {
        guard let by = record?["decided_by"], let login = by["login"]?.string else {
            if let by = record?["ended_by"]?.string { return "Ended by \(by)." }
            return ""
        }
        let role = by["as"]?.string == "controller" ? " as the controller" : ""
        return "Decided by \(login)\(role), harness \(by["harness"]?.string ?? "unknown"). The ledger holds the record "
            + "and the reason."
    }

    /// "It overrode claim c-81d2; what runs under it keeps running."
    private func overrode(_ record: JSONValue?) -> String {
        guard case .array(let ids)? = record?["outcome"]?["overrode"], !ids.isEmpty else { return "" }
        return "It overrode \(ids.compactMap(\.string).map(Format.shortClaim).joined(separator: ", ")); "
            + "what runs under \(ids.count == 1 ? "it" : "them") keeps running."
    }

    @ViewBuilder
    private func refused(_ refusal: ControlRefusal) -> some View {
        switch refusal {
        case .notSignedIn(let said):
            Answer(glyph: .triangle, tone: .orange, title: "Not signed in",
                   detail: (said.map { "The collector says: \($0). " } ?? "This device keeps no token for this collector. ")
                       + "Nothing was sent that could be carried out.")
            SheetButton(title: "Sign in", kind: .primary) {
                controls.close()
                navigator.open(Deeplink(destination: .more))
            }
            .padding(.horizontal, 16)
        case .notAuthenticated(let why):
            Answer(glyph: .triangle, tone: .orange, title: "Not sent", detail: "\(why) The token was not read, so nothing was sent.")
        case .readOnly(let said):
            Answer(glyph: .triangle, tone: .orange, title: "This account is read-only",
                   detail: "The collector says: \(said). Nothing was done.")
        case .address(let said):
            Answer(glyph: .triangle, tone: .orange, title: "Refused from this address",
                   detail: "The collector says: \(said). It takes controls only from its control networks"
                       + (account.who?.address.map { "; it sees this device at \($0)" } ?? "") + ". Nothing was done.")
        case .conflict(let said, let actionID):
            Answer(glyph: .diamond, tone: .orange, title: "Refused",
                   detail: "The collector says: \(said). Nothing was done"
                       + (actionID.map { "; the refusal is journaled as \(Format.shortAction($0))." } ?? "."))
            if let actionID {
                SheetButton(title: "Open its journal entry", kind: .tonal) {
                    controls.close()
                    navigator.push(.journal(actionID))
                }
                .padding(.horizontal, 16)
            }
        case .uncertain(let said, let actionID):
            Answer(glyph: .dashedRing, tone: .violet, title: "Outcome uncertain",
                   detail: "The collector says: \(said). It recorded the request"
                       + (actionID.map { " as \(Format.shortAction($0))" } ?? "")
                       + " and cannot say whether it took effect. Do not send it again; read what is known first.")
            if let actionID {
                SheetButton(title: "Open the action", kind: .tonal) {
                    controls.close()
                    navigator.push(.action(actionID))
                }
                .padding(.horizontal, 16)
            }
        case .settledBefore(let said):
            Answer(glyph: .dashedRing, tone: .violet, title: "Already settled",
                   detail: "An earlier attempt got no answer, and now the collector says: \(said). That attempt may be "
                       + "what settled it. The record on the screen behind says how it stands.")
        case .rejected(let status, let said):
            Answer(glyph: .triangle, tone: .orange, title: "Refused (\(status))", detail: "The collector says: \(said). Nothing was done.")
        }
        SheetButton(title: "Close", kind: .plain, height: 44) { controls.close() }.padding(.horizontal, 16)
    }

    @ViewBuilder
    private func unknown(attempts: Int, _ doubt: ControlDoubt) -> some View {
        let count = "\(attempts) \(attempts == 1 ? "attempt" : "attempts")"
        // What is not known, and why: the same sentences as the Android sheet.
        let why = switch doubt {
        case .noAnswer: "\(count) got no answer."
        case .said(let said): "The collector says: \(said)."
        case .notTheCollector(let status):
            "Something answered \(status) without the collector's JSON, so it may not have been the collector: "
                + "a sign-in page of this network, or another machine at its address."
        case .notAskedAgain(let reason): "\(reason) Nothing was sent this time. The \(count) sent before got no answer."
        }
        let again = if case .notAskedAgain = doubt { true } else { false }
        Answer(glyph: .dashedRing, tone: .violet, title: again ? "Not sent again, outcome unknown" : "Sent, outcome unknown",
               detail: why + " The collector may have recorded it. Asking again sends the same request ID, so it is carried "
                   + "out at most once; it is kept on this device until the collector answers.")
        VStack(spacing: 8) {
            SheetButton(title: "Ask again", systemImage: "arrow.clockwise", kind: .primary) { controls.runner?.send(.confirm) }
                .accessibilityIdentifier("confirm.again")
            SheetButton(title: "Close and keep it", kind: .plain, height: 44) { controls.close() }
        }
        .padding(.horizontal, 16)
    }
}

/// The collector's answer, as a mark, a word and a sentence.
private struct Answer: View {
    let glyph: Glyph
    let tone: Tone
    let title: String
    let detail: String

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            GlyphMark(glyph: glyph, tone: tone, size: 26).padding(.top, 2)
            VStack(alignment: .leading, spacing: 6) {
                Text(title).fleetFont(.headline, weight: .bold).foregroundStyle(tone.text)
                Text(detail).fleetFont(.link).foregroundStyle(Palette.secondary).lineSpacing(3)
            }
        }
        .padding(.horizontal, 16)
        .padding(.top, 6)
        .padding(.bottom, 16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("confirm.answer")
    }
}

/// A sheet's button: 50 points tall, as the rendering draws them.
struct SheetButton: View {
    enum Kind {
        case primary, caution, tonal, outline, plain

        init(_ kind: ConfirmSpec.Choice.Kind) {
            switch kind {
            case .primary: self = .primary
            case .caution: self = .caution
            case .tonal: self = .tonal
            case .outline: self = .outline
            }
        }
    }

    let title: String
    var systemImage: String?
    var kind: Kind = .primary
    var height: CGFloat = 50
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                if let systemImage { Image(systemName: systemImage).font(.system(size: 16, weight: .semibold)) }
                Text(title).lineLimit(1).minimumScaleFactor(0.7)
            }
            .font(.system(size: 17, weight: .semibold))
            .foregroundStyle(kind == .primary || kind == .caution ? Palette.canvas : kind == .tonal ? Palette.text : Palette.blueText)
            .padding(.horizontal, 12)
            .frame(maxWidth: .infinity, minHeight: height)
            .background {
                switch kind {
                case .primary: RoundedRectangle(cornerRadius: 12).fill(Palette.blue)
                case .caution: RoundedRectangle(cornerRadius: 12).fill(Palette.orange)
                case .tonal: RoundedRectangle(cornerRadius: 12).fill(Palette.tonal)
                case .outline: RoundedRectangle(cornerRadius: 12).stroke(Palette.outline, lineWidth: 1)
                case .plain: EmptyView()
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}
