#include "BrowserDevToolsPanel.h"

#include <QHBoxLayout>
#include <QLabel>
#include <QPushButton>
#include <QSplitter>
#include <QVBoxLayout>
#include <QWebEnginePage>
#include <QWebEngineProfile>
#include <QWebEngineView>

BrowserDevToolsPanel::BrowserDevToolsPanel(QSplitter *splitter,
    QWebEnginePage *inspected,
    const std::function<void(QWebEnginePage *)> &configurePage)
    : QDialog(splitter, Qt::Widget), m_splitter(splitter), m_inspected(inspected)
{
    setObjectName("browserDevTools");
    setWindowFlags(Qt::Widget);
    splitter->addWidget(this);
    setWindowTitle(tr("Developer tools"));
    setAttribute(Qt::WA_DeleteOnClose);
    setMinimumHeight(160);

    auto *layout = new QVBoxLayout(this);
    layout->setContentsMargins(0, 0, 0, 0);
    auto *toolbar = new QHBoxLayout;
    toolbar->addWidget(new QLabel(tr("Developer tools"), this));
    toolbar->addStretch();
    m_dockButton = new QPushButton(tr("Undock"), this);
    m_dockButton->setObjectName("browserDevToolsDock");
    toolbar->addWidget(m_dockButton);
    auto *closeButton = new QPushButton(tr("Close"), this);
    closeButton->setObjectName("browserDevToolsClose");
    toolbar->addWidget(closeButton);
    layout->addLayout(toolbar);

    auto *tools = new QWebEngineView(this);
    tools->setObjectName("browserDevToolsView");
    auto *page = new QWebEnginePage(inspected->profile(), tools);
    if (configurePage)
        configurePage(page);
    tools->setPage(page);
    layout->addWidget(tools, 1);

    connect(m_dockButton, &QPushButton::clicked, this, &BrowserDevToolsPanel::toggleDock);
    connect(closeButton, &QPushButton::clicked, this, &QDialog::close);
    connect(this, &QDialog::finished, this, [this](int) {
        if (m_inspected)
            m_inspected->setDevToolsPage(nullptr);
    });
    // Materialize the visible frontend before Chromium attaches the inspector.
    show();
    inspected->setDevToolsPage(page);
    splitter->setSizes({qMax(240, splitter->height() * 2 / 3),
        qMax(180, splitter->height() / 3)});
}

void BrowserDevToolsPanel::toggleDock()
{
    if (!m_splitter)
        return;

    m_undocked = !m_undocked;
    if (m_undocked) {
        setParent(m_splitter, Qt::Window);
        resize(1000, 700);
        m_dockButton->setText(tr("Dock"));
    } else {
        setParent(m_splitter, Qt::Widget);
        m_splitter->addWidget(this);
        m_dockButton->setText(tr("Undock"));
        m_splitter->setSizes({qMax(240, m_splitter->height() * 2 / 3),
            qMax(180, m_splitter->height() / 3)});
    }

    show();
    raise();
    activateWindow();
}
