import UIKit

/// Shown when a page can't load and nothing is cached for it.
final class OfflineView: UIView {
    var onRetry: (() -> Void)?

    override init(frame: CGRect) {
        super.init(frame: frame)
        backgroundColor = UIColor(red: 0.039, green: 0.039, blue: 0.039, alpha: 1)

        let mark = UILabel()
        mark.text = "R"
        mark.font = .systemFont(ofSize: 30, weight: .heavy)
        mark.textColor = .black
        mark.textAlignment = .center
        mark.backgroundColor = .white
        mark.layer.cornerRadius = 18
        mark.layer.masksToBounds = true

        let title = UILabel()
        title.text = "You're offline"
        title.font = .systemFont(ofSize: 24, weight: .bold)
        title.textColor = .white
        title.textAlignment = .center

        let body = UILabel()
        body.text = "Rollback needs a connection for this page. Once you've opened Home online, it opens offline too, and trips you log from a saved route wait on this phone until you're back."
        body.font = .systemFont(ofSize: 15)
        body.textColor = UIColor(white: 0.64, alpha: 1)
        body.textAlignment = .center
        body.numberOfLines = 0

        var config = UIButton.Configuration.filled()
        config.title = "Try again"
        config.baseBackgroundColor = .white
        config.baseForegroundColor = .black
        config.cornerStyle = .large
        config.contentInsets = NSDirectionalEdgeInsets(top: 12, leading: 22, bottom: 12, trailing: 22)
        let button = UIButton(configuration: config, primaryAction: UIAction { [weak self] _ in self?.onRetry?() })

        let stack = UIStackView(arrangedSubviews: [mark, title, body, button])
        stack.axis = .vertical
        stack.alignment = .center
        stack.spacing = 14
        stack.setCustomSpacing(22, after: mark)
        stack.setCustomSpacing(24, after: body)
        stack.translatesAutoresizingMaskIntoConstraints = false
        addSubview(stack)
        NSLayoutConstraint.activate([
            mark.widthAnchor.constraint(equalToConstant: 64),
            mark.heightAnchor.constraint(equalToConstant: 64),
            stack.centerXAnchor.constraint(equalTo: safeAreaLayoutGuide.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: safeAreaLayoutGuide.centerYAnchor),
            stack.leadingAnchor.constraint(greaterThanOrEqualTo: safeAreaLayoutGuide.leadingAnchor, constant: 32),
            stack.trailingAnchor.constraint(lessThanOrEqualTo: safeAreaLayoutGuide.trailingAnchor, constant: -32),
            body.widthAnchor.constraint(lessThanOrEqualToConstant: 340),
        ])
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) is not used") }
}
