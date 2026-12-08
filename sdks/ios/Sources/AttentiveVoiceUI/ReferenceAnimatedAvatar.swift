#if os(iOS)
import os
import SwiftUI
import WebKit

// Hosts the original WebGL renderer locally. The call and its audio stay native;
// only the palette, texture, state and scalar output level enter the web view.
struct ReferenceAnimatedAvatar: View {
    let theme: AnimatedAgentTheme
    let speaking: Bool
    let connected: Bool
    let energy: Float
    let reduceMotion: Bool
    @Binding var ready: Bool
    @State private var visible = false
    @State private var windowActive = false
    @State private var rendererFailed = false

    var body: some View {
        let state = ReferenceShaderState(theme: theme, speaking: speaking, connected: connected,
                                         energy: energy, reduceMotion: reduceMotion,
                                         sceneActive: windowActive, visible: visible)
        ZStack {
            if !ready { ProgressView().tint(CallerTheme.muted) }
            if rendererFailed {
                LinearGradient(colors: theme.palette.map { value in
                    Color(.sRGB, red: Double((value >> 16) & 255) / 255,
                          green: Double((value >> 8) & 255) / 255, blue: Double(value & 255) / 255)
                }, startPoint: .topLeading, endPoint: .bottomTrailing)
                    .frame(width: CallerTheme.avatarDiameter, height: CallerTheme.avatarDiameter)
                    .clipShape(Circle())
            }
            ReferenceShaderView(state: state, onReady: { available in
                rendererFailed = !available
                ready = true
            }, onWindowActivity: { windowActive = $0 })
                .opacity(ready && !rendererFailed ? 1 : 0)
        }
            .onAppear { visible = true }
            .onDisappear { visible = false }
            .task {
                try? await Task.sleep(for: .seconds(15))
                guard !Task.isCancelled, !ready else { return }
                rendererFailed = true
                ready = true
            }
    }
}

struct ReferenceShaderView: UIViewRepresentable {
    let state: ReferenceShaderState
    let onReady: (Bool) -> Void
    var onWindowActivity: (Bool) -> Void = { _ in }

    func makeCoordinator() -> Coordinator { Coordinator(onReady: onReady) }

    func makeUIView(context: Context) -> WKWebView {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        if let script = Self.referenceScript() {
            configuration.userContentController.addUserScript(
                WKUserScript(source: script, injectionTime: .atDocumentEnd, forMainFrameOnly: true))
        } else {
            DispatchQueue.main.async { context.coordinator.reportReady(false) }
        }
        let view = ShaderWebView(configuration: configuration)
        let coordinator = context.coordinator
        view.onActivity = { [weak view, weak coordinator] active in
            coordinator?.onWindowActivity(active)
            if active, let view { coordinator?.recoverRenderer(in: view) }
        }
        coordinator.onWindowActivity = onWindowActivity
        view.navigationDelegate = coordinator
        view.isOpaque = false
        view.backgroundColor = .clear
        view.scrollView.backgroundColor = .clear
        view.scrollView.isScrollEnabled = false
        view.isUserInteractionEnabled = false
        context.coordinator.pending = state
        view.loadHTMLString(Self.document, baseURL: nil)
        return view
    }

    func updateUIView(_ view: WKWebView, context: Context) {
        context.coordinator.onReady = onReady
        context.coordinator.onWindowActivity = onWindowActivity
        context.coordinator.apply(state, to: view)
    }

    static func dismantleUIView(_ view: WKWebView, coordinator: Coordinator) {
        view.evaluateJavaScript("window.attentivePause && window.attentivePause()", completionHandler: nil)
        view.stopLoading()
        view.navigationDelegate = nil
        (view as? ShaderWebView)?.onActivity = nil
    }

    static let document = """
    <!doctype html><html><head>
    <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">
    <style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:transparent}
    body{display:grid;place-items:center}
    blue-circle{display:block;width:\(CallerTheme.avatarDiameter)px;height:\(CallerTheme.avatarDiameter)px;will-change:transform}</style>
    </head><body><blue-circle id="avatar"></blue-circle></body></html>
    """

    static func referenceScript() -> String? {
        guard let jsURL = Bundle.module.url(forResource: "blue-circle", withExtension: "js"),
              let pngURL = Bundle.module.url(forResource: "fallback", withExtension: "png"),
              let source = try? String(contentsOf: jsURL, encoding: .utf8),
              let image = try? Data(contentsOf: pngURL),
              source.contains("export class BlueCircle"),
              source.contains("new URL('./fallback.png', import.meta.url)") else { return nil }
        // Load the shader module and fallback locally without network access.
        let bundled = source
            .replacingOccurrences(of: "export class BlueCircle", with: "class BlueCircle")
            .replacingOccurrences(of: "new URL('./fallback.png', import.meta.url)",
                                  with: "'data:image/png;base64,\(image.base64EncodedString())'")
        return bundled + """

        window.attentiveSetAnimation = function(state) {
          const circle = document.getElementById('avatar');
          if (!circle) return;
          const wasPaused = !!circle.nativePaused;
          circle.nativePaused = !!state.paused;
          const colors = state.colors.join(',');
          if (circle.getAttribute('colors') !== colors) circle.setAttribute('colors', colors);
          if (circle.getAttribute('texture') !== state.texture) circle.setAttribute('texture', state.texture);
          if (circle.getAttribute('mode') !== state.mode) circle.setAttribute('mode', state.mode);
          circle.intensity = state.intensity;
          const rendered = !!(circle.gl && !circle.gl.isContextLost() && circle.program && circle.canvas &&
                               circle.canvas.style.visibility === 'visible');
          const shouldAnimate = rendered && circle.visible && !document.hidden && !circle.motion?.matches && !circle.nativePaused;
          if (rendered && circle.motion && (wasPaused !== circle.nativePaused || !!circle.frame !== shouldAnimate)) {
            circle.update();
          }
          return { rendered, mode: state.mode, intensity: state.intensity, paused: state.paused,
                   visible: !!circle.visible, documentHidden: document.hidden, reducedMotion: !!circle.motion?.matches,
                   frameScheduled: !!circle.frame, elapsed: rendered ? circle.elapsed : 0 };
        };
        window.attentivePause = function() {
          const circle = document.getElementById('avatar');
          if (circle) { circle.nativePaused = true; circle.intensity = 0; if (circle.motion && circle.update) circle.update(); }
        };
        """
    }

    final class Coordinator: NSObject, WKNavigationDelegate {
        var pending: ReferenceShaderState?
        var onReady: (Bool) -> Void
        var onWindowActivity: (Bool) -> Void = { _ in }
        private var documentLoaded = false
        private var lastAvailability: Bool?
        private var lastSent: ReferenceShaderState?
        private var applying = false
        private var loadGeneration = 0
        private var processTerminated = false
        private var didReload = false
        private var lastReport: String?
        private let logger = Logger(subsystem: "ai.odion.attentive", category: "Animation")

        init(onReady: @escaping (Bool) -> Void) { self.onReady = onReady }

        func reportReady(_ available: Bool) {
            guard lastAvailability != available else { return }
            lastAvailability = available
            onReady(available)
        }

        func apply(_ state: ReferenceShaderState, to view: WKWebView) {
            pending = state
            guard documentLoaded, !applying, state != lastSent, let encoded = try? JSONEncoder().encode(state),
                  let json = String(data: encoded, encoding: .utf8) else { return }
            lastSent = state
            applying = true
            let generation = loadGeneration
            let script = "window.attentiveSetAnimation && window.attentiveSetAnimation(\(json))"
            view.evaluateJavaScript(script) { [weak self, weak view] value, error in
                guard let self, self.loadGeneration == generation else { return }
                self.applying = false
                let info = value as? [String: Any] ?? [:]
                let rendered = (info["rendered"] as? Bool) == true
                self.reportReady(rendered)
                self.reportDiagnostics(info, state: state, error: error)
                #if DEBUG
                NotificationCenter.default.post(name: Notification.Name("AttentiveVoiceUI.ReferenceShaderStatus"),
                                                object: nil, userInfo: info.merging(["rendered": rendered]) { _, new in new })
                #endif
                if let view, let pending = self.pending, pending != state { self.apply(pending, to: view) }
            }
        }

        private func reportDiagnostics(_ info: [String: Any], state: ReferenceShaderState, error: Error?) {
            let flags = ["rendered", "visible", "documentHidden", "reducedMotion", "frameScheduled"]
                .map { key in "\(key)=\(info[key] as? Bool == true)" }
            let code = error.map { String(($0 as NSError).code) } ?? "none"
            let report = (flags + ["nativePaused=\(state.paused)", "windowActive=\(state.sceneActive)",
                                   "nativeReduceMotion=\(state.reduceMotion)", "viewVisible=\(state.visible)",
                                   "speaking=\(state.mode == "talking")", "bridgeError=\(code)"]).joined(separator: " ")
            guard report != lastReport else { return }
            lastReport = report
            let elapsed = info["elapsed"] as? Double ?? 0
            logger.debug("orb \(report, privacy: .public) elapsed=\(elapsed, format: .fixed(precision: 0))")
        }

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            documentLoaded = true
            if let pending { apply(pending, to: webView) }
        }

        func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
            logger.debug("orb navigation failed code=\((error as NSError).code)")
            reportReady(false)
        }

        func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
            logger.debug("orb navigation failed code=\((error as NSError).code)")
            reportReady(false)
        }

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            logger.debug("orb content process terminated")
            loadGeneration += 1
            documentLoaded = false
            applying = false
            lastSent = nil
            processTerminated = true
            reportReady(false)
            if (webView as? ShaderWebView)?.windowActive == true { recoverRenderer(in: webView) }
        }

        func recoverRenderer(in webView: WKWebView) {
            guard processTerminated, !didReload else { return }
            processTerminated = false
            didReload = true
            lastReport = nil
            logger.debug("orb reloading content after process termination")
            webView.loadHTMLString(ReferenceShaderView.document, baseURL: nil)
        }

        func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                     decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
            decisionHandler(navigationAction.request.url?.scheme == "about" ? .allow : .cancel)
        }
    }
}

// The embedded renderer follows the window it is attached to. SwiftUI's scene
// environment can differ from that window's lifecycle in a UIKit host.
private final class ShaderWebView: WKWebView {
    var onActivity: ((Bool) -> Void)?
    private(set) var windowActive = false

    init(configuration: WKWebViewConfiguration) {
        super.init(frame: .zero, configuration: configuration)
        let center = NotificationCenter.default
        for name in [UIScene.didActivateNotification, UIScene.willDeactivateNotification,
                     UIApplication.didBecomeActiveNotification, UIApplication.willResignActiveNotification,
                     UIWindow.didBecomeVisibleNotification, UIWindow.didBecomeHiddenNotification] {
            center.addObserver(self, selector: #selector(activityChanged(_:)), name: name, object: nil)
        }
    }

    required init?(coder: NSCoder) { nil }

    override func didMoveToWindow() {
        super.didMoveToWindow()
        updateWindowActivity()
    }

    private func updateWindowActivity() {
        let active = window.map { window in
            let foreground = window.windowScene.map { $0.activationState == .foregroundActive }
                ?? (UIApplication.shared.applicationState == .active)
            return foreground && !window.isHidden
        } ?? false
        setActivity(active)
    }

    @objc private func activityChanged(_ notification: Notification) {
        guard let window else { setActivity(false); return }
        if let changedWindow = notification.object as? UIWindow {
            if changedWindow === window { updateWindowActivity() }
            return
        }
        guard !window.isHidden else { setActivity(false); return }
        if let scene = window.windowScene {
            guard (notification.object as? UIScene) === scene else { return }
            setActivity(notification.name == UIScene.didActivateNotification)
        } else {
            guard notification.name == UIApplication.didBecomeActiveNotification ||
                    notification.name == UIApplication.willResignActiveNotification else { return }
            setActivity(notification.name == UIApplication.didBecomeActiveNotification)
        }
    }

    private func setActivity(_ active: Bool) {
        guard windowActive != active else { return }
        windowActive = active
        DispatchQueue.main.async { [weak self] in
            guard let self, self.windowActive == active else { return }
            self.onActivity?(active)
        }
    }
}

#endif
