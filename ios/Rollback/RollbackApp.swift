import SwiftUI

/// Rollback for iPhone and iPad: the Rollback web app in a native shell, with printing,
/// downloads, camera and location, and the site's offline Home.
@main
struct RollbackApp: App {
    var body: some Scene {
        WindowGroup {
            WebContainer()
                // The site pads itself for the status bar and home indicator (top and bottom). The left and
                // right edges stay inside the safe area, so nothing goes under a side inset or a vertical
                // bar when iPhone Duo is unfolded or the phone is on its side.
                .ignoresSafeArea(edges: .vertical)
                .background(Color(red: 0.039, green: 0.039, blue: 0.039).ignoresSafeArea())
                .preferredColorScheme(.dark)
        }
    }
}

struct WebContainer: UIViewControllerRepresentable {
    func makeUIViewController(context: Context) -> WebViewController { WebViewController() }
    func updateUIViewController(_ controller: WebViewController, context: Context) {}
}
