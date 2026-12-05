import UIKit
import WebKit

/// Hosts the Rollback site in a WKWebView and fills the gaps a bare web view has on iOS:
/// window.print(), file downloads (CSV/ZIP exports), links that open new tabs,
/// links to other sites (opened in Safari), pull to refresh, and a native offline screen.
final class WebViewController: UIViewController {
    static let productionHost = "rollback-production.up.railway.app"

    #if DEBUG
    /// Debug builds only: `-RollbackURL http://127.0.0.1:5000/` in the scheme's launch arguments points the
    /// app at a local server (for checking layouts against the local demo data in the simulator).
    static let debugURL = UserDefaults.standard.string(forKey: "RollbackURL").flatMap(URL.init(string:))
    #else
    static let debugURL: URL? = nil
    #endif

    static let home = debugURL ?? URL(string: "https://\(productionHost)/?source=ios")!
    static let siteHost = debugURL?.host ?? productionHost

    private var webView: WKWebView!
    private let refresh = UIRefreshControl()
    private let offline = OfflineView()
    private let ink = UIColor(red: 0.039, green: 0.039, blue: 0.039, alpha: 1)
    private var finishedDownload: URL?

    override func loadView() {
        let config = WKWebViewConfiguration()
        // Only Rollback's site navigates inside the app (see WKAppBoundDomains in Info.plist).
        // iOS needs this before the site's service worker runs, which makes Home open offline.
        config.limitsNavigationsToAppBoundDomains = Self.debugURL == nil   // a local debug server isn't app-bound
        config.websiteDataStore = .default()          // keeps you logged in between launches
        config.applicationNameForUserAgent = "RollbackiOS/1.0"

        // A web view ignores window.print(); send it to the native print sheet instead.
        let printShim = "window.print = function () { window.webkit.messageHandlers.print.postMessage(document.title); };"
        config.userContentController.addUserScript(
            WKUserScript(source: printShim, injectionTime: .atDocumentStart, forMainFrameOnly: false))
        config.userContentController.add(WeakMessageHandler(self), name: "print")

        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = true
        webView.isOpaque = false
        webView.backgroundColor = ink
        webView.scrollView.backgroundColor = ink
        webView.scrollView.contentInsetAdjustmentBehavior = .never   // the site handles safe areas
        #if DEBUG
        if #available(iOS 16.4, *) { webView.isInspectable = true }
        #endif

        refresh.tintColor = .white
        refresh.addTarget(self, action: #selector(reload), for: .valueChanged)
        webView.scrollView.refreshControl = refresh

        let container = UIView()
        container.backgroundColor = ink
        webView.translatesAutoresizingMaskIntoConstraints = false
        offline.translatesAutoresizingMaskIntoConstraints = false
        container.addSubview(webView)
        container.addSubview(offline)
        NSLayoutConstraint.activate([
            webView.topAnchor.constraint(equalTo: container.topAnchor),
            webView.bottomAnchor.constraint(equalTo: container.bottomAnchor),
            webView.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            webView.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            offline.topAnchor.constraint(equalTo: container.topAnchor),
            offline.bottomAnchor.constraint(equalTo: container.bottomAnchor),
            offline.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            offline.trailingAnchor.constraint(equalTo: container.trailingAnchor),
        ])
        offline.isHidden = true
        offline.onRetry = { [weak self] in self?.retry() }
        view = container
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        webView.load(URLRequest(url: Self.home))
    }

    override var preferredStatusBarStyle: UIStatusBarStyle { .lightContent }

    @objc private func reload() {
        if webView.url == nil { webView.load(URLRequest(url: Self.home)) } else { webView.reload() }
    }

    private func retry() {
        offline.isHidden = true
        reload()
    }

    private func isOurSite(_ url: URL?) -> Bool {
        guard let host = url?.host?.lowercased() else { return false }
        return host == Self.siteHost
    }

    private func printPage(title: String?) {
        let controller = UIPrintInteractionController.shared
        let info = UIPrintInfo(dictionary: nil)
        info.outputType = .general
        info.jobName = (title?.isEmpty == false ? title : webView.title) ?? "Rollback"
        controller.printInfo = info
        controller.printFormatter = webView.viewPrintFormatter()
        controller.present(animated: true)
    }

    private func share(_ fileURL: URL) {
        let sheet = UIActivityViewController(activityItems: [fileURL], applicationActivities: nil)
        sheet.popoverPresentationController?.sourceView = view            // iPad
        sheet.popoverPresentationController?.sourceRect = CGRect(x: view.bounds.midX, y: view.bounds.midY, width: 1, height: 1)
        present(sheet, animated: true)
    }
}

// MARK: - Navigation: stay on Rollback's site, send everything else to Safari, show the offline screen

extension WebViewController: WKNavigationDelegate {
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        let scheme = url.scheme?.lowercased() ?? ""
        if scheme == "about" || scheme == "blob" || scheme == "data" { return decisionHandler(.allow) }
        if isOurSite(url) { return decisionHandler(.allow) }
        // Another site (the IRS, a map, the disclaimer's links) or mailto:/tel:: open it outside the app.
        UIApplication.shared.open(url)
        decisionHandler(.cancel)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping @MainActor (WKNavigationResponsePolicy) -> Void) {
        let disposition = (response.response as? HTTPURLResponse)?
            .value(forHTTPHeaderField: "Content-Disposition")?.lowercased() ?? ""
        if disposition.hasPrefix("attachment") || !response.canShowMIMEType {
            decisionHandler(.download)       // CSV and ZIP exports
        } else {
            decisionHandler(.allow)
        }
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        refresh.endRefreshing()
        offline.isHidden = true
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        handle(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        handle(error)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        webView.reload()
    }

    private func handle(_ error: Error) {
        refresh.endRefreshing()
        let ns = error as NSError
        if ns.domain == NSURLErrorDomain && ns.code == NSURLErrorCancelled { return }
        if ns.domain == "WebKitErrorDomain" && ns.code == 102 { return }   // frame load interrupted (a download)
        // Nothing cached to show (the service worker serves Home offline once you've opened it online).
        offline.isHidden = false
    }
}

// MARK: - New tabs and JavaScript dialogs

extension WebViewController: WKUIDelegate {
    /// Links with target="_blank" (the report package, the printable log) open in the same view;
    /// swipe back to return.
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if action.targetFrame == nil, let url = action.request.url {
            if isOurSite(url) { webView.load(action.request) } else { UIApplication.shared.open(url) }
        }
        return nil
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping @MainActor (Bool) -> Void) {
        let alert = UIAlertController(title: nil, message: message, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "Cancel", style: .cancel) { _ in completionHandler(false) })
        alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler(true) })
        present(alert, animated: true)
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping @MainActor () -> Void) {
        let alert = UIAlertController(title: nil, message: message, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler() })
        present(alert, animated: true)
    }
}

// MARK: - Downloads: save to a temporary file, then offer the share sheet (Files, Mail, AirDrop…)

extension WebViewController: WKDownloadDelegate {
    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String,
                  completionHandler: @escaping @MainActor (URL?) -> Void) {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let name = suggestedFilename.isEmpty ? "rollback-download" : suggestedFilename
        let target = dir.appendingPathComponent(name)
        finishedDownload = target
        completionHandler(target)
    }

    func downloadDidFinish(_ download: WKDownload) {
        if let file = finishedDownload { share(file) }
        finishedDownload = nil
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        finishedDownload = nil
        let alert = UIAlertController(title: "Download failed", message: error.localizedDescription, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "OK", style: .default))
        present(alert, animated: true)
    }
}

// MARK: - window.print() from the page

extension WebViewController: WKScriptMessageHandler {
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        if message.name == "print" { printPage(title: message.body as? String) }
    }
}

/// WKUserContentController keeps a strong reference to its handlers; this breaks the cycle.
private final class WeakMessageHandler: NSObject, WKScriptMessageHandler {
    weak var target: WKScriptMessageHandler?
    init(_ target: WKScriptMessageHandler) { self.target = target }
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        target?.userContentController(controller, didReceive: message)
    }
}
