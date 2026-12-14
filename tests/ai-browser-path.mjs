// Use the installed Chrome or a caller-supplied isolated browser.
export const browserPath = process.env.PI_TEST_BROWSER || ({
  darwin: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  win32: "C:/Program Files/Google/Chrome/Application/chrome.exe",
})[process.platform];
