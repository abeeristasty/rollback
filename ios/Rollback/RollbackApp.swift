import SwiftUI

/// Rollback for iPhone and iPad: the Rollback web app in a native shell, with printing,
/// downloads, camera and location, and the site's offline Home.
@main
struct RollbackApp: App {
    var body: some Scene {
        WindowGroup {
            WebContainer()
                .ignoresSafeArea()           // the site pads itself for the notch and home bar
                .background(Color(red: 0.039, green: 0.039, blue: 0.039))
                .preferredColorScheme(.dark)
        }
    }
}

struct WebContainer: UIViewControllerRepresentable {
    func makeUIViewController(context: Context) -> WebViewController { WebViewController() }
    func updateUIViewController(_ controller: WebViewController, context: Context) {}
}
