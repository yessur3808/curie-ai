#if canImport(SwiftUI) && canImport(AppKit)
import AppKit
import CurieCompanionCore
import SwiftUI

@MainActor
final class CompanionAppModel: ObservableObject {
    @Published var presenceState: PresenceState = .idle
    @Published var statusText: String = "Standing by (local-first, zero idle animation burn)."
    @Published var flags = PresenceFeatureFlags()
    @Published var reducedMotionOverride: Bool = false
    @Published var cloudConfig = CloudFastLaneConfig()
    @Published var disclosure = CloudDisclosure()
    @Published var transcript: [TranscriptItem] = [
        TranscriptItem(
            speaker: "curie",
            text: "Curie macOS Companion ready. Wake listening, Pilot, and Cloud Fast Lane default OFF."
        )
    ]

    let wakeEngine = WakeVoiceEngine()
    let pilotEngine = PilotAccessibilityEngine()

    init() {
        pilotEngine.enqueuePlan(
            PilotActionPlan(
                id: "pilot-mac-demo-01",
                previewId: "preview-demo-0001",
                payloadHash: "sha256:demo-plan-0001",
                title: "Draft tomorrow standup bullet points in Notes",
                appName: "Notes",
                usesVision: false,
                requiresApproval: true,
                steps: [
                    PilotActionStep(
                        id: 1,
                        action: "focus_app",
                        targetRole: "AXApplication",
                        targetLabel: "Notes",
                        detail: "Focus allowlisted app Notes via Accessibility API.",
                        mutating: false
                    ),
                    PilotActionStep(
                        id: 2,
                        action: "type_text",
                        targetRole: "AXTextArea",
                        targetLabel: "Daily Standup",
                        detail: "Insert 3 standup bullets (screened: no passwords/cards).",
                        mutating: true,
                        textPayload: "- Ship Presence HUD\n- Verify Mac Accessibility\n- Review dry-run logs"
                    ),
                ]
            )
        )
    }

    func togglePushToTalk() {
        let next = !wakeEngine.pushToTalkActive
        wakeEngine.setPushToTalk(active: next)
        presenceState = next ? .listening : .idle
        statusText = next
            ? "Push-to-Talk active (local mic only — no cloud audio)."
            : "Standing by."
    }

    func triggerEmergencyStop() {
        pilotEngine.triggerEmergencyStop(reason: "Owner triggered macOS Companion Emergency Stop")
        flags.pilotEnabled = false
        presenceState = .idle
        statusText = "Emergency Stop engaged — all Pilot actions halted."
    }

    func toggleCloudKillSwitch() {
        cloudConfig.killSwitch.toggle()
        if cloudConfig.killSwitch {
            cloudConfig.enabled = false
            flags.cloudFastLane = false
            disclosure = CloudDisclosure(
                route: "local",
                provider: "Curie Local Runtime",
                model: "local GGUF",
                fallbackReason: "Cloud Fast Lane kill switch engaged."
            )
        }
    }
}

/// Low-resource floating NSPanel hosting the always-on-top Curie Orb & HUD.
@MainActor
final class OrbHUDPanelController {
    private var panel: NSPanel?

    func show(model: CompanionAppModel) {
        if let existing = panel {
            existing.orderFrontRegardless()
            return
        }
        let hosting = NSHostingController(rootView: FloatingOrbHUDView(model: model))
        let panel = NSPanel(
            contentRect: NSRect(x: 0, y: 0, width: 320, height: 112),
            styleMask: [.nonactivatingPanel, .titled, .fullSizeContentView, .closable],
            backing: .buffered,
            defer: false
        )
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.titleVisibility = .hidden
        panel.titlebarAppearsTransparent = true
        panel.isMovableByWindowBackground = true
        panel.contentViewController = hosting
        panel.center()
        panel.orderFrontRegardless()
        self.panel = panel
    }
}

struct FloatingOrbHUDView: View {
    @ObservedObject var model: CompanionAppModel
    @Environment(\.accessibilityReduceMotion) private var systemReduceMotion

    private var reducedMotion: Bool {
        systemReduceMotion || model.reducedMotionOverride
    }

    private var accentColor: Color {
        switch model.presenceState {
        case .idle: return .cyan
        case .listening: return .green
        case .thinking: return .purple
        case .speaking: return .teal
        case .toolRunning: return .yellow
        case .approvalNeeded: return .orange
        case .error: return .red
        }
    }

    var body: some View {
        HStack(spacing: 12) {
            // Static vector orb in idle/error or reduced-motion: zero idle GPU/CPU burn.
            ZStack {
                Circle()
                    .fill(accentColor.opacity(0.22))
                    .frame(width: 48, height: 48)
                Circle()
                    .strokeBorder(accentColor, lineWidth: 2)
                    .frame(width: 48, height: 48)
                Circle()
                    .fill(accentColor)
                    .frame(width: 18, height: 18)
            }
            .accessibilityLabel("Curie orb state: \(model.presenceState.displayLabel)")

            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 6) {
                    Text("Curie")
                        .font(.headline)
                    Text(model.presenceState.displayLabel.uppercased())
                        .font(.caption2.bold())
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(accentColor.opacity(0.2))
                        .clipShape(Capsule())
                    if model.presenceState == .listening {
                        Text("MIC LOCAL")
                            .font(.caption2.bold())
                            .foregroundStyle(.green)
                    }
                }
                Text(model.statusText)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                Text("Route: \(model.disclosure.provider) (\(model.disclosure.model))")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }

            Spacer(minLength: 0)

            VStack(spacing: 6) {
                Button(model.wakeEngine.pushToTalkActive ? "Stop" : "PTT") {
                    model.togglePushToTalk()
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.small)

                Button("Stop") {
                    model.triggerEmergencyStop()
                }
                .buttonStyle(.bordered)
                .tint(.red)
                .controlSize(.small)
                .help("Emergency Stop all macOS Pilot actions")
            }
        }
        .padding(12)
        .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .strokeBorder(accentColor.opacity(reducedMotion ? 0.35 : 0.55), lineWidth: 1)
        )
        .frame(width: 320)
    }
}

struct CompanionControlCenterView: View {
    @ObservedObject var model: CompanionAppModel

    var body: some View {
        TabView {
            wakeTab
                .tabItem { Label("Wake & Voice ID", systemImage: "waveform") }
            pilotTab
                .tabItem { Label("macOS Pilot", systemImage: "hand.raised") }
            cloudTab
                .tabItem { Label("Cloud Fast Lane", systemImage: "cloud") }
        }
        .padding(16)
        .frame(minWidth: 580, minHeight: 440)
    }

    private var wakeTab: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Local Wake Word & Owner Voice ID (No Cloud Audio)")
                .font(.headline)
            Toggle(
                "Enable local wake listening (default OFF)",
                isOn: Binding(
                    get: { model.wakeEngine.wakeListeningEnabled },
                    set: { enabled in
                        let active = model.wakeEngine.setWakeListening(enabled: enabled)
                        model.flags.wakeListening = active
                    }
                )
            )
            .disabled(!model.wakeEngine.isOwnerEnrolled)

            HStack {
                Text("Wake phrase:")
                TextField(
                    "Curie",
                    text: Binding(
                        get: { model.wakeEngine.wakePhrase },
                        set: { model.wakeEngine.setWakePhrase($0) }
                    )
                )
                .textFieldStyle(.roundedBorder)
                .frame(maxWidth: 200)
            }

            Text("Enrollment progress: \(model.wakeEngine.enrolledPhrasesCount)/3 local phrases")
                .font(.subheadline)
            HStack {
                Button("Record Local Enrollment Phrase") {
                    _ = try? model.wakeEngine.recordEnrollmentPhrase()
                }
                .disabled(model.wakeEngine.isOwnerEnrolled)

                Button("Delete Local Voiceprint", role: .destructive) {
                    try? model.wakeEngine.deleteVoiceprint()
                    model.flags.wakeListening = false
                }
            }
            Spacer()
        }
    }

    private var pilotTab: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("macOS Pilot Accessibility Companion")
                    .font(.headline)
                Spacer()
                Button("Emergency Stop", role: .destructive) {
                    model.triggerEmergencyStop()
                }
                .keyboardShortcut(".", modifiers: [.command, .shift])
            }
            Toggle(
                "Enable Pilot (default OFF)",
                isOn: Binding(
                    get: { model.pilotEngine.pilotEnabled },
                    set: { model.flags.pilotEnabled = model.pilotEngine.setPilotEnabled($0) }
                )
            )
            .disabled(model.pilotEngine.emergencyStopActive)
            Toggle("Dry-Run Mode (default ON)", isOn: $model.pilotEngine.dryRunMode)
            Toggle("Optional Screenshot / Vision Consent (default OFF)", isOn: $model.pilotEngine.visionConsentEnabled)

            List(model.pilotEngine.pendingPlans) { plan in
                VStack(alignment: .leading, spacing: 4) {
                    Text("\(plan.title) [\(plan.status.rawValue)]").font(.subheadline.bold())
                    Text("App: \(plan.appName) · Preview: \(plan.previewId)").font(.caption).foregroundStyle(.secondary)
                    if plan.status == .pendingApproval && !model.pilotEngine.emergencyStopActive {
                        HStack {
                            Button(model.pilotEngine.dryRunMode ? "Approve (Dry-Run)" : "Approve") {
                                _ = try? model.pilotEngine.approveAndExecute(
                                    planId: plan.id,
                                    expectedPayloadHash: plan.payloadHash
                                )
                            }
                            Button("Deny", role: .cancel) {
                                model.pilotEngine.denyPlan(planId: plan.id)
                            }
                        }
                    }
                }
            }
        }
    }

    private var cloudTab: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("Optional Free Cloud Fast Lane")
                    .font(.headline)
                Spacer()
                Button(model.cloudConfig.killSwitch ? "Kill Switch ENGAGED" : "Engage Kill Switch", role: .destructive) {
                    model.toggleCloudKillSwitch()
                }
            }
            Toggle(
                "Enable Free Cloud Fast Lane for non-private casual turns (default OFF)",
                isOn: Binding(
                    get: { model.cloudConfig.enabled },
                    set: { next in
                        model.cloudConfig.enabled = next && !model.cloudConfig.killSwitch
                        model.flags.cloudFastLane = model.cloudConfig.enabled
                    }
                )
            )
            .disabled(model.cloudConfig.killSwitch)

            Text("Privacy Router guarantee: memory, email, calendar, files, secrets, personal data, and tool evidence NEVER leave your host. API keys are managed only in Curie's Vault.")
                .font(.caption)
                .foregroundStyle(.secondary)

            Text("Active disclosure: \(model.disclosure.provider) — \(model.disclosure.model)")
                .font(.subheadline)
            Spacer()
        }
    }
}

@main
struct CurieCompanionApp: App {
    @StateObject private var model = CompanionAppModel()
    private let hudController = OrbHUDPanelController()

    var body: some Scene {
        WindowGroup("Curie Companion") {
            CompanionControlCenterView(model: model)
                .onAppear { hudController.show(model: model) }
        }

        MenuBarExtra("Curie", systemImage: model.presenceState == .listening ? "waveform.circle.fill" : "sparkles") {
            Text("State: \(model.presenceState.displayLabel)")
            Button("Show Floating Orb HUD") { hudController.show(model: model) }
            Button(model.wakeEngine.pushToTalkActive ? "Stop Push-to-Talk" : "Push-to-Talk") {
                model.togglePushToTalk()
            }
            .keyboardShortcut(.space, modifiers: [.option])
            Divider()
            Button("Emergency Stop Pilot") { model.triggerEmergencyStop() }
                .keyboardShortcut(".", modifiers: [.command, .shift])
            Toggle("Reduced Motion", isOn: $model.reducedMotionOverride)
            Divider()
            Button("Quit Curie Companion") { NSApplication.shared.terminate(nil) }
        }
    }
}
#else
import Foundation

@main
struct CurieCompanionStub {
    static func main() {
        print("CurieCompanion UI requires macOS 14+ with SwiftUI and AppKit.")
    }
}
#endif
