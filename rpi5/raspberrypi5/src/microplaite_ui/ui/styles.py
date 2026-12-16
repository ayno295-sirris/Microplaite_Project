"""Qt style sheet.

ISA-101 style palette: neutral grey surfaces, green only for "running",
orange for a consequence the operator must know about, red only for an
alarm and for STOP.
"""

CHECKBOX_INDICATOR_SIZE_PX = 28

QSS = """
/* Every widget names the family: a re-polished widget otherwise falls back to the default font. */
QWidget {
    font-family: Inter;
}

QMainWindow,
QWidget#appShell,
QWidget#appRoot,
QWidget#RecipesPage {
    background: #e9edf1;
    color: #111820;
}

QLabel {
    color: #111820;
}

QWidget#topBar {
    background: #ffffff;
    border-bottom: 1px solid #cfd6de;
}

QLabel#pageTitle,
QLabel#recipes_title_label {
    font-size: 24px;
    font-weight: 800;
}

QLabel#pageName {
    color: #4a5563;
    font-size: 15px;
    font-weight: 600;
}

QLabel#clockLabel {
    font-size: 20px;
    font-weight: 600;
}

QLabel#portLabel,
QLabel#recipes_port_label,
QLabel#caption,
QLabel#recipe_selection_caption,
QLabel#recipe_preview_caption,
QLabel#smallText,
QLabel#recipe_name_caption,
QLabel#recipe_step_caption,
QLabel#recipe_progress_caption,
QLabel#recipe_state_caption,
QLabel#bottomStatus {
    color: #4a5563;
}

QLabel#portLabel,
QLabel#recipes_port_label {
    font-size: 13px;
}

QLabel#caption,
QLabel#recipe_selection_caption,
QLabel#recipe_preview_caption {
    font-size: 13px;
    font-weight: 700;
    letter-spacing: 1px;
}

QLabel#captionLarge {
    color: #4a5563;
    font-size: 18px;
    font-weight: 700;
}

QLabel#smallText {
    font-size: 14px;
}

QLabel#tinyText {
    color: #4a5563;
    font-size: 12px;
}

QLabel#sectionTitle {
    font-size: 19px;
    font-weight: 800;
}

QLabel#trendLabel {
    color: #4a5563;
    font-size: 13px;
    font-weight: 700;
    letter-spacing: 1px;
}

QLabel#temperatureValue {
    font-size: 60px;
    font-weight: 800;
}

QLabel#temperatureValueStale {
    color: #9aa5b1;
    font-size: 60px;
    font-weight: 800;
}

QLabel#detailTempValue {
    font-size: 48px;
    font-weight: 800;
}

QLabel#hugeValue {
    font-size: 56px;
    font-weight: 800;
}

QLabel#mediumValue,
QLabel#recipe_name_label {
    font-size: 28px;
    font-weight: 700;
}

QLabel#metricValue {
    font-size: 22px;
    font-weight: 700;
}

QLabel#footerValue,
QLabel#recipe_step_label,
QLabel#recipe_progress_label,
QLabel#recipe_state_label {
    font-size: 19px;
    font-weight: 700;
}

QLabel#infoText,
QLabel#recipe_error_label {
    font-size: 16px;
    color: #111820;
}

QLabel#pidName {
    color: #4a5563;
    font-size: 17px;
}

QLabel#pidValue {
    color: #111820;
    font-size: 17px;
    font-weight: 700;
}

QLabel#neoStateValue {
    color: #145c2e;
    font-size: 56px;
    font-weight: 800;
}

QLabel#bottomStatus {
    font-size: 13px;
}

QLabel#previewBadge {
    background: #f1f3f5;
    border-radius: 11px;
    color: #4a5563;
    font-size: 13px;
    font-weight: 700;
    padding: 3px 10px;
}

QFrame#card,
QFrame#recipes_card,
QFrame#recipe_preview_card,
QFrame#temperatureCard,
QFrame#thermalCard,
QFrame#pumpCard,
QFrame#timelapseCard,
QFrame#loggingCard,
QFrame#cameraCard {
    background: #ffffff;
    border: 1px solid #cfd6de;
    border-radius: 10px;
}

QFrame#cameraPreview,
QFrame#cameraFullPreview,
QLabel#cameraPreview,
QLabel#cameraFullPreview {
    background: #1f2a37;
    border: 0;
    border-radius: 8px;
    color: #cfd6de;
    font-size: 18px;
}

QLabel#cameraText {
    color: #cfd6de;
    font-size: 18px;
}

QFrame#statusDotOk,
QFrame#statusDotOff,
QFrame#statusDotError {
    border: 0;
    border-radius: 6px;
}

QFrame#statusDotOk {
    background: #17803d;
}

QFrame#statusDotOff {
    background: #9aa5b1;
}

QFrame#statusDotError {
    background: #c62828;
}

QLabel#statusPillRunning,
QLabel#statusPillIdle,
QLabel#statusPillError,
QLabel#statusPillDisconnected,
QLabel#chipOk,
QLabel#chipNeutral,
QLabel#chipWarning,
QLabel#chipAlarm {
    min-height: 30px;
    max-height: 34px;
    border-radius: 15px;
    padding: 2px 14px;
    font-size: 14px;
    font-weight: 700;
    qproperty-alignment: AlignCenter;
}

QLabel#statusPillRunning,
QLabel#chipOk {
    background: #e3f2e8;
    color: #145c2e;
}

QLabel#statusPillIdle,
QLabel#chipNeutral {
    background: #f1f3f5;
    color: #4a5563;
}

QLabel#chipWarning {
    background: #fff3dc;
    color: #7a4500;
}

QLabel#statusPillError,
QLabel#statusPillDisconnected,
QLabel#chipAlarm {
    background: #fdecec;
    color: #9b1c1c;
}

QFrame#alarmBarNone {
    background: #e9edf1;
    border-bottom: 1px solid #cfd6de;
}

QFrame#alarmBarWarning {
    background: #fff3dc;
    border-bottom: 1px solid #c77700;
}

QFrame#alarmBarAlarm {
    background: #c62828;
}

QLabel#alarmTitle {
    font-size: 17px;
    font-weight: 800;
}

QLabel#alarmDetail {
    font-size: 14px;
}

QFrame#alarmBarNone QLabel {
    color: #4a5563;
}

QFrame#alarmBarWarning QLabel {
    color: #7a4500;
}

QFrame#alarmBarAlarm QLabel {
    color: #ffffff;
}

QWidget#navBar {
    background: #e9edf1;
}

QPushButton#navButton,
QPushButton#navButtonActive {
    border-radius: 10px;
    font-size: 16px;
    font-weight: 700;
}

QPushButton#navButton {
    background: #ffffff;
    border: 1px solid #cfd6de;
    color: #1f2a37;
}

QPushButton#navButtonActive {
    background: #1f2a37;
    border: 1px solid #1f2a37;
    color: #ffffff;
}

QPushButton {
    border: 0;
    border-radius: 10px;
    color: #ffffff;
    font-weight: 700;
}

QPushButton#primaryButton,
QPushButton#okButton,
QPushButton#recipe_start_button {
    background: #1f2a37;
    font-size: 17px;
}

QPushButton#primaryButton:hover,
QPushButton#okButton:hover,
QPushButton#recipe_start_button:hover {
    background: #111820;
}

QPushButton#stopButton {
    background: #c62828;
    font-size: 36px;
}

QPushButton#stopButtonCompact,
QPushButton#recipes_global_stop_button {
    background: #c62828;
    font-size: 22px;
    letter-spacing: 1px;
}

QPushButton#stopButtonSmall,
QPushButton#recipe_stop_button {
    background: #c62828;
    font-size: 18px;
}

QPushButton#stopButton:hover,
QPushButton#stopButtonCompact:hover,
QPushButton#stopButtonSmall:hover,
QPushButton#recipes_global_stop_button:hover,
QPushButton#recipe_stop_button:hover {
    background: #a32020;
}

QPushButton#secondaryButton,
QPushButton#recipes_back_button,
QPushButton#recipes_reconnect_button,
QPushButton#tabButton,
QPushButton#smallDarkButton,
QPushButton#setpointButton,
QPushButton#setpointButtonCompact,
QPushButton#rpmStepButton,
QPushButton#fieldStepButton {
    background: #ffffff;
    border: 1px solid #9aa5b1;
    color: #1f2a37;
}

QPushButton#secondaryButton,
QPushButton#recipes_back_button,
QPushButton#recipes_reconnect_button {
    font-size: 16px;
}

QPushButton#secondaryButton:hover,
QPushButton#recipes_back_button:hover,
QPushButton#recipes_reconnect_button:hover,
QPushButton#tabButton:hover,
QPushButton#smallDarkButton:hover,
QPushButton#setpointButton:hover,
QPushButton#setpointButtonCompact:hover,
QPushButton#rpmStepButton:hover,
QPushButton#fieldStepButton:hover {
    background: #f1f3f5;
}

QPushButton#bannerButton {
    background: #ffffff;
    color: #9b1c1c;
    font-size: 16px;
}

QPushButton#tabButton,
QPushButton#tabButtonActive {
    font-size: 16px;
}

QPushButton#tabButtonActive {
    background: #1f2a37;
    border: 1px solid #1f2a37;
}

QPushButton#smallDarkButton {
    font-size: 24px;
}

QPushButton#setpointButton {
    font-size: 28px;
}

QPushButton#setpointButtonCompact {
    font-size: 26px;
}

QPushButton#rpmStepButton {
    font-size: 40px;
}

QPushButton#fieldStepButton {
    font-size: 28px;
}

QPushButton:disabled,
QPushButton#primaryButton:disabled,
QPushButton#okButton:disabled,
QPushButton#secondaryButton:disabled,
QPushButton#smallDarkButton:disabled,
QPushButton#bannerButton:disabled,
QPushButton#setpointButton:disabled,
QPushButton#setpointButtonCompact:disabled,
QPushButton#rpmStepButton:disabled,
QPushButton#fieldStepButton:disabled,
QPushButton#recipe_start_button:disabled,
QPushButton#recipe_stop_button:disabled,
QPushButton#stopButtonSmall:disabled {
    background: #f1f3f5;
    border: 1px solid #cfd6de;
    color: #9aa5b1;
}

QProgressBar {
    background: #e9edf1;
    border: 0;
    border-radius: 5px;
}

QProgressBar::chunk {
    background: #4a5563;
    border-radius: 5px;
}

QSlider {
    background: transparent;
}

QSlider::groove:horizontal {
    background: #e9edf1;
    height: 18px;
    border-radius: 9px;
}

QSlider::sub-page:horizontal {
    background: #4a5563;
    border-radius: 9px;
}

QSlider::handle:horizontal {
    background: #ffffff;
    border: 1px solid #9aa5b1;
    width: 38px;
    margin: -10px 0;
    border-radius: 19px;
}

QSlider::sub-page:horizontal:disabled {
    background: #cfd6de;
}

QSpinBox,
QDoubleSpinBox,
QComboBox {
    min-height: 34px;
    border: 1px solid #9aa5b1;
    border-radius: 8px;
    padding: 2px 8px;
    background: #ffffff;
    color: #111820;
    font-size: 17px;
}

QSpinBox:disabled,
QDoubleSpinBox:disabled,
QComboBox:disabled {
    color: #6b7684;
    background: #f1f3f5;
    border: 1px solid #cfd6de;
}

QDoubleSpinBox#rpmSpinBox {
    min-height: 68px;
    font-size: 28px;
    font-weight: 700;
    padding: 2px 18px;
}

QSpinBox#touchSpinBox,
QDoubleSpinBox#touchSpinBox {
    min-height: 44px;
    font-size: 20px;
    font-weight: 700;
    padding: 2px 14px;
}

QCheckBox {
    color: #111820;
    font-size: 16px;
    spacing: 8px;
    min-height: 36px;
}

QCheckBox::indicator {
    width: @CHECKBOX_INDICATOR_SIZE@px;
    height: @CHECKBOX_INDICATOR_SIZE@px;
}

QPlainTextEdit#recipe_preview {
    background: #ffffff;
    border: 0;
    color: #111820;
    font-size: 17px;
}

QPlainTextEdit#logBox {
    background: #111820;
    border: 0;
    border-radius: 8px;
    color: #e9edf1;
    font-family: Consolas, monospace;
    font-size: 12px;
    padding: 8px 10px;
}
""".replace("@CHECKBOX_INDICATOR_SIZE@", str(CHECKBOX_INDICATOR_SIZE_PX))
