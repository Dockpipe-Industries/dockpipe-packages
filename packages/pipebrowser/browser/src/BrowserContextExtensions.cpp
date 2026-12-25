#include "BrowserContextExtensions.h"

#if QT_CONFIG(webengine_extensions)
#include <QDialogButtonBox>
#include <QDir>
#include <QFile>
#include <QFileSystemWatcher>
#include <QJsonDocument>
#include <QLabel>
#include <QListWidget>
#include <QMessageBox>
#include <QPushButton>
#include <QSaveFile>
#include <QTimer>
#include <QVBoxLayout>
#include <QWebEngineExtensionManager>

namespace {
// Each approval can retain a bounded 64 MiB package snapshot.
constexpr int maximumGrants = 8;
constexpr int maximumGrantBytes = 16384;

QJsonObject readObject(const QString &path, int limit)
{
    QFile file(path);
    const QFileInfo info(path);
    if (!info.isFile() || info.isSymLink() || !file.open(QIODevice::ReadOnly))
        return {};

    const auto contents = file.read(limit + 1);
    if (contents.size() > limit)
        return {};

    return QJsonDocument::fromJson(contents).object();
}

QString selectedId(QListWidget *list)
{
    auto *item = list->currentItem();
    return item ? item->data(Qt::UserRole).toString() : QString();
}
}

BrowserContextExtensions::BrowserContextExtensions(QWebEngineProfile *profile,
    const QString &storage,
    const QString &context,
    QWidget *parent)
    : QDialog(parent), m_profile(profile),
      m_file(QDir(storage).filePath("extension-grants.json")), m_context(context),
      m_catalog(nullptr), m_list(new QListWidget(this)), m_status(new QLabel(this)),
      m_toggle(new QPushButton(this)), m_open(new QPushButton(tr("Open extension"), this))
{
    setObjectName("browserContextExtensions");
    setWindowTitle(tr("Extensions for this browser context"));
    resize(580, 390);
    auto *layout = new QVBoxLayout(this);
    auto *description = new QLabel(tr("Choose an enabled local extension to trust only in this context. "
        "Install or update extensions in the local browser.\nContext: %1").arg(context));
    description->setTextFormat(Qt::PlainText);
    description->setWordWrap(true);
    layout->addWidget(description);
    layout->addWidget(m_list);
    m_status->setTextFormat(Qt::PlainText);
    m_status->setWordWrap(true);
    layout->addWidget(m_status);
    auto *buttons = new QDialogButtonBox(QDialogButtonBox::Close);
    buttons->addButton(m_toggle, QDialogButtonBox::ActionRole);
    buttons->addButton(m_open, QDialogButtonBox::ActionRole);
    layout->addWidget(buttons);
    m_toggle->setObjectName("browserContextTrust");
    connect(buttons, &QDialogButtonBox::rejected, this, &QDialog::reject);
    connect(m_list, &QListWidget::currentRowChanged, this, [this]() {
        const QString id = selectedId(m_list);
        m_toggle->setEnabled(!id.isEmpty());
        m_toggle->setText(m_grants.contains(id) ? tr("Revoke trust") : tr("Review and trust…"));
        m_open->setEnabled(m_copies.contains(id));
    });
    connect(m_toggle, &QPushButton::clicked, this, [this]() {
        const QString id = selectedId(m_list);
        if (m_grants.contains(id))
            revoke(id);
        else if (!id.isEmpty())
            review(id);
    });
    connect(m_open, &QPushButton::clicked, this, [this]() {
        const auto copy = m_copies.value(selectedId(m_list));
        if (!copy)
            return;

        for (const auto &extension : m_profile->extensionManager()->extensions()) {
            const auto url = extension.actionPopupUrl();
            if (extension.isEnabled() && QFileInfo(extension.path()) == QFileInfo(copy->path())
                && url.scheme() == "chrome-extension" && url.host() == extension.id()) {
                hide();
                emit openUrl(url);
                return;
            }
        }
        m_status->setText(tr("No extension popup is available."));
    });

    auto *manager = profile->extensionManager();
    connect(manager, &QWebEngineExtensionManager::loadFinished, this,
        [this, manager](const QWebEngineExtensionInfo &extension) {
            QString id;
            for (auto it = m_copies.cbegin(); it != m_copies.cend(); ++it) {
                if (QFileInfo(it.value()->path()) == QFileInfo(extension.path())) {
                    id = it.key();
                    break;
                }
            }
            if (id.isEmpty()) {
                // A revoke can arrive while WebEngine is still loading the copy.
                if (extension.isLoaded()) {
                    manager->setExtensionEnabled(extension, false);
                    manager->unloadExtension(extension);
                }
                return;
            }

            if (!extension.isLoaded() || !extension.error().isEmpty()) {
                revoke(id);
                m_status->setText(tr("Could not load extension: %1").arg(extension.error()));
                return;
            }

            checkCatalog();
            if (!m_copies.contains(id))
                return;

            manager->setExtensionEnabled(extension, true);
            m_status->setText(tr("Enabled %1 in this context.").arg(extension.name()));
        });
    auto *watcher = new QFileSystemWatcher(this);
    connect(watcher, &QFileSystemWatcher::directoryChanged, this, [this]() { checkCatalog(); });
    const auto watchCatalog = [this, watcher]() {
        if (watcher->directories().isEmpty() && QDir(m_catalog.m_root).exists())
            watcher->addPath(m_catalog.m_root);
    };
    watchCatalog();
    auto *timer = new QTimer(this);
    connect(timer, &QTimer::timeout, this, [this, watchCatalog]() {
        if (!m_grants.isEmpty()) {
            watchCatalog();
            checkCatalog();
        }
    });
    timer->start(5000);

    restore();
}

void BrowserContextExtensions::refresh()
{
    const QString previous = selectedId(m_list);
    m_list->clear();
    m_toggle->setEnabled(false);
    m_open->setEnabled(false);
    QString error;
    if (!m_catalog.loadRegistry(&error)) {
        m_status->setText(error);
        return;
    }

    QStringList ids = m_grants.keys();
    for (const auto &id : m_catalog.m_entries.keys()) {
        if (m_catalog.enabled(id) && !m_grants.contains(id))
            ids.append(id);
    }
    for (const auto &id : ids) {
        const QString path = QDir(m_catalog.m_root).filePath(id + "/manifest.json");
        const auto manifest = readObject(path, 1024 * 1024);
        const QString name = manifest.value("name").toString().left(120);
        const QString state = m_grants.contains(id) ? tr("Trusted") : tr("Not trusted");
        auto *row = new QListWidgetItem(tr("%1 — %2\n%3").arg(name, state, id), m_list);
        row->setData(Qt::UserRole, id);
        if (id == previous)
            m_list->setCurrentItem(row);
    }
    if (!m_list->currentItem())
        m_list->setCurrentRow(0);
    if (ids.isEmpty())
        m_status->setText(tr("Enable an extension in the local browser first."));
}

bool BrowserContextExtensions::save(const QJsonObject &grants)
{
    const QJsonObject state{{"context", m_context}, {"grants", grants}, {"version", 1}};
    const auto data = QJsonDocument(state).toJson(QJsonDocument::Compact);
    QSaveFile file(m_file);
    if (QFileInfo(m_file).isSymLink() || !file.open(QIODevice::WriteOnly)
        || file.write(data) != data.size() || !file.commit()) {
        m_status->setText(tr("Could not save extension approvals. Check the profile directory."));
        return false;
    }
    m_grants = grants;
    return true;
}

void BrowserContextExtensions::activate(const QString &id,
    const std::shared_ptr<QTemporaryDir> &copy)
{
    m_copies.insert(id, copy);
    m_profile->extensionManager()->loadExtension(copy->path());
}

void BrowserContextExtensions::restore()
{
    const auto state = readObject(m_file, maximumGrantBytes);
    if (state.value("version").toInt() != 1 || state.value("context").toString() != m_context)
        return;

    const auto grants = state.value("grants").toObject();
    if (grants.size() > maximumGrants)
        return;

    for (const auto &id : grants.keys()) {
        auto copy = std::make_shared<QTemporaryDir>();
        if (!copy->isValid())
            continue;

        QString error;
        const auto digest = m_catalog.snapshot(id, copy->path(), &error);
        if (digest.isEmpty() || digest != grants.value(id).toString().toLatin1())
            continue;

        m_grants.insert(id, grants.value(id));
        activate(id, copy);
    }
    if (m_grants != grants)
        save(m_grants);
}

void BrowserContextExtensions::review(const QString &id)
{
    if (m_grants.size() >= maximumGrants) {
        m_status->setText(tr("Revoke an extension before adding more than eight to this context."));
        return;
    }

    auto copy = std::make_shared<QTemporaryDir>();
    if (!copy->isValid()) {
        m_status->setText(tr("Unable to prepare a private extension copy."));
        return;
    }
    QString error;
    const auto digest = m_catalog.snapshot(id, copy->path(), &error);
    if (digest.isEmpty()) {
        m_status->setText(error);
        return;
    }

    const auto manifest = readObject(copy->filePath("manifest.json"), 1024 * 1024);
    const QString permissions = extensionPermissions(copy->path(), &error);
    if (!error.isEmpty()) {
        m_status->setText(error);
        return;
    }

    auto *prompt = new QMessageBox(QMessageBox::Question, tr("Trust in this browser context?"),
        {}, QMessageBox::Yes | QMessageBox::Cancel, this);
    prompt->setAttribute(Qt::WA_DeleteOnClose);
    prompt->setTextFormat(Qt::PlainText);
    prompt->setText(tr("%1 (%2)\nID: %3\nContext: %4\n\n%5")
        .arg(manifest.value("name").toString(), manifest.value("version").toString(),
            id, m_context, permissions));
    prompt->setInformativeText(tr("This extension can access matching pages and services on the selected network."));
    prompt->button(QMessageBox::Yes)->setText(tr("Trust in this context"));
    prompt->setDefaultButton(QMessageBox::Cancel);
    connect(prompt, &QMessageBox::finished, this, [this, id, digest, copy](int result) {
        if (result != QMessageBox::Yes || m_grants.contains(id))
            return;

        QJsonObject grants = m_grants;
        grants.insert(id, QString::fromLatin1(digest));
        if (save(grants)) {
            activate(id, copy);
            refresh();
        }
    });
    prompt->open();
}

void BrowserContextExtensions::revoke(const QString &id)
{
    auto grants = m_grants;
    grants.remove(id);
    auto copy = m_copies.take(id);
    if (copy) {
        auto *manager = m_profile->extensionManager();
        for (const auto &extension : manager->extensions()) {
            if (QFileInfo(extension.path()) == QFileInfo(copy->path())) {
                manager->setExtensionEnabled(extension, false);
                manager->unloadExtension(extension);
            }
        }
    }

    if (save(grants)) {
        refresh();
        m_status->setText(tr("Extension access revoked in this context."));
    }
}

void BrowserContextExtensions::checkCatalog()
{
    QString error;
    const bool loaded = m_catalog.loadRegistry(&error);
    for (const auto &id : m_grants.keys()) {
        const auto entry = m_catalog.m_entries.value(id).toObject();
        const QString generation = entry.value("installation").toString();
        if (!loaded || !m_catalog.enabled(id)
            || m_grants.value(id).toString().section(':', 1) != generation)
            revoke(id);
    }
}
#endif
