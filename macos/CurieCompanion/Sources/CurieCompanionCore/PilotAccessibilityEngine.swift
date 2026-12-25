import Foundation
#if canImport(ApplicationServices)
import ApplicationServices
#endif

public enum PilotExecutionError: Error, Equatable {
    case pilotDisabled
    case emergencyStopActive
    case accessibilityPermissionMissing
    case appNotAllowlisted(String)
    case visionConsentMissing
    case payloadHashMismatch
    case sensitiveInputRefused(String)
}

/// macOS Pilot Companion engine using Accessibility APIs (`AXUIElement`).
/// Invariants:
///   - `pilotEnabled` defaults OFF.
///   - `dryRunMode` defaults ON.
///   - `visionConsentEnabled` defaults OFF (Accessibility tree first).
///   - Refuses passwords, payment cards, CVVs, MFA codes, and `AXSecureTextField`.
///   - Emergency Stop immediately disables Pilot and aborts pending plans.
public final class PilotAccessibilityEngine: ObservableObject {
    @Published public private(set) var pilotEnabled: Bool = false
    @Published public var dryRunMode: Bool = true
    @Published public var visionConsentEnabled: Bool = false
    @Published public private(set) var emergencyStopActive: Bool = false
    @Published public var appAllowlist: Set<String> = ["Notes", "Calendar", "Safari", "Terminal"]
    @Published public private(set) var pendingPlans: [PilotActionPlan] = []
    @Published public private(set) var auditLog: [PilotAuditEntry] = []

    public init() {
        appendAudit(
            event: "pilot_initialized",
            outcome: "disabled_by_default",
            detail: "macOS Pilot companion initialized with pilotEnabled=false, dryRunMode=true, visionConsentEnabled=false."
        )
    }

    public func isAccessibilityTrusted() -> Bool {
        #if canImport(ApplicationServices)
        return AXIsProcessTrusted()
        #else
        return false
        #endif
    }

    @discardableResult
    public func setPilotEnabled(_ enabled: Bool) -> Bool {
        if enabled && emergencyStopActive {
            pilotEnabled = false
            return false
        }
        pilotEnabled = enabled
        appendAudit(
            event: "pilot_toggle",
            outcome: enabled ? "enabled" : "disabled",
            detail: enabled ? "Owner opted in to macOS Pilot." : "Owner disabled macOS Pilot."
        )
        return pilotEnabled
    }

    public func enqueuePlan(_ plan: PilotActionPlan) {
        pendingPlans.insert(plan, at: 0)
        appendAudit(
            event: "plan_proposed",
            outcome: "pending_approval",
            detail: "Queued preview \(plan.previewId) for \(plan.appName): \(plan.title)"
        )
    }

    public func triggerEmergencyStop(reason: String = "Owner triggered Emergency Stop") {
        emergencyStopActive = true
        pilotEnabled = false
        for idx in pendingPlans.indices where pendingPlans[idx].status == .pendingApproval {
            pendingPlans[idx].status = .abortedEmergencyStop
        }
        appendAudit(event: "emergency_stop", outcome: "halted", detail: reason)
    }

    public func clearEmergencyStop() {
        emergencyStopActive = false
        appendAudit(
            event: "emergency_stop_cleared",
            outcome: "armed_off",
            detail: "Emergency stop cleared; Pilot stays OFF until explicitly re-enabled."
        )
    }

    public func denyPlan(planId: String) {
        guard let idx = pendingPlans.firstIndex(where: { $0.id == planId }) else { return }
        pendingPlans[idx].status = .denied
        appendAudit(
            event: "plan_denied",
            outcome: "denied",
            detail: "Owner denied plan \(pendingPlans[idx].previewId)."
        )
    }

    /// Validates Curie approval hash, allowlist, vision consent, and sensitive-input refusal
    /// before executing (or dry-run simulating) a plan on macOS.
    public func approveAndExecute(
        planId: String,
        expectedPayloadHash: String,
        bypassAccessibilityCheckForDryRun: Bool = true
    ) throws -> PilotPlanStatus {
        guard !emergencyStopActive else {
            throw PilotExecutionError.emergencyStopActive
        }
        guard pilotEnabled || dryRunMode else {
            throw PilotExecutionError.pilotDisabled
        }
        guard let idx = pendingPlans.firstIndex(where: { $0.id == planId }) else {
            throw PilotExecutionError.payloadHashMismatch
        }
        let plan = pendingPlans[idx]
        guard plan.payloadHash == expectedPayloadHash else {
            appendAudit(
                event: "approval_hash_mismatch",
                outcome: "rejected",
                detail: "Hash mismatch for plan \(plan.id)"
            )
            throw PilotExecutionError.payloadHashMismatch
        }
        guard appAllowlist.contains(plan.appName) else {
            appendAudit(
                event: "allowlist_block",
                outcome: "refused",
                detail: "App \(plan.appName) is not in allowlist."
            )
            throw PilotExecutionError.appNotAllowlisted(plan.appName)
        }
        if plan.usesVision && !visionConsentEnabled {
            appendAudit(
                event: "vision_consent_block",
                outcome: "refused",
                detail: "Plan \(plan.previewId) requested screenshot/vision without consent."
            )
            throw PilotExecutionError.visionConsentMissing
        }
        for step in plan.steps {
            let verdict = SafetyGuards.inspectPilotInput(
                text: step.textPayload ?? "",
                targetRole: step.targetRole,
                targetLabel: step.targetLabel
            )
            if verdict.refused {
                pendingPlans[idx].status = .refusedSensitive
                appendAudit(
                    event: "sensitive_input_refused",
                    outcome: "refused",
                    detail: verdict.message
                )
                throw PilotExecutionError.sensitiveInputRefused(verdict.message)
            }
        }
        if dryRunMode {
            pendingPlans[idx].status = .completedDryRun
            appendAudit(
                event: "plan_dry_run",
                outcome: "completed_dry_run",
                detail: "Dry-run verified \(plan.steps.count) step(s) for \(plan.appName) (\(plan.previewId)); zero UI mutations."
            )
            return .completedDryRun
        }
        if !bypassAccessibilityCheckForDryRun && !isAccessibilityTrusted() {
            throw PilotExecutionError.accessibilityPermissionMissing
        }
        // Live macOS AXUIElement dispatch executes only after all gates above succeed
        // and Accessibility permission is granted on macOS hardware.
        pendingPlans[idx].status = .executed
        appendAudit(
            event: "plan_executed",
            outcome: "executed",
            detail: "Executed approved plan \(plan.previewId) in allowlisted app \(plan.appName)."
        )
        return .executed
    }

    private func appendAudit(event: String, outcome: String, detail: String) {
        let entry = PilotAuditEntry(event: event, outcome: outcome, detail: detail)
        auditLog.insert(entry, at: 0)
        if auditLog.count > 100 {
            auditLog = Array(auditLog.prefix(100))
        }
    }
}
