// A single anonymous document. Script-free transport and offline rendering use different processes.
// Build with tools/build_isolated_reader.ps1 on Windows x64.
using Microsoft.Web.WebView2.Core;
using System;
using System.IO;
using System.Net;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Forms;

internal static class IsolatedReader
{
    const int Limit = 5 * 1024 * 1024;
    static CoreWebView2Controller controller;
    static bool receiving;
    static int result = 1;

    // One bounded header line followed by the original response bytes.
    static void WriteResponse(int status, string metadata, MemoryStream body)
    {
        if (metadata.Length > 4096 || metadata.IndexOfAny(new[] { '\r', '\n', '\0' }) >= 0) return;
        byte[] line = Encoding.UTF8.GetBytes(status + " " + metadata + "\n");
        Stream output = Console.OpenStandardOutput();
        output.Write(line, 0, line.Length);
        if (body != null) body.WriteTo(output);
        output.Flush();
        result = 0;
    }

    static async void Open(IntPtr handle, string profile, string address, string host, string url, DynamicPage page)
    {
        try
        {
            var options = new CoreWebView2EnvironmentOptions(page != null ? DynamicPage.NetworkIsolation :
                "--no-proxy-server --disable-background-networking --host-resolver-rules=\"MAP " + host + " "
                + address + ", MAP * ~NOTFOUND\"");
            options.AllowSingleSignOnUsingOSPrimaryAccount = false;
            var env = await CoreWebView2Environment.CreateAsync(null, profile, options);
            var session = env.CreateCoreWebView2ControllerOptions();
            session.IsInPrivateModeEnabled = true;
            controller = await env.CreateCoreWebView2ControllerAsync(handle, session);
            controller.IsVisible = false;
            controller.Bounds = new System.Drawing.Rectangle(0, 0, 1280, 900);
            var view = controller.CoreWebView2;
            view.Settings.IsScriptEnabled = false;
            view.Settings.IsWebMessageEnabled = false;
            view.Settings.AreHostObjectsAllowed = false;
            view.Settings.AreDefaultScriptDialogsEnabled = false;
            view.Settings.IsPasswordAutosaveEnabled = false;
            view.Settings.IsGeneralAutofillEnabled = false;
            view.Settings.AreDevToolsEnabled = false;
            view.NewWindowRequested += (s, e) => { e.Handled = true; };
            view.PermissionRequested += (s, e) => { e.State = CoreWebView2PermissionState.Deny; };
            view.LaunchingExternalUriScheme += (s, e) => { e.Cancel = true; };
            view.DownloadStarting += (s, e) => { e.Cancel = true; };
            view.BasicAuthenticationRequested += (s, e) => { e.Cancel = true; };
            view.ClientCertificateRequested += (s, e) => { e.Cancel = true; e.Handled = true; };
            view.FrameNavigationStarting += (s, e) => { e.Cancel = true; };
            view.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All);
            if (page != null) {
                await page.Render(env, view);
                return;
            }
            view.NavigationStarting += (s, e) => {
                // Redirects return to Python for URL policy, DNS validation and a fresh session.
                if (e.IsRedirected || e.Uri != url) {
                    e.Cancel = true;
                    // WebView2 can deliver this event before the 3xx response headers.
                    if (e.IsRedirected && !receiving) {
                        receiving = true;
                        WriteResponse(302, e.Uri, null);
                        Application.ExitThread();
                    }
                }
            };
            bool sent = false;
            view.WebResourceRequested += (s, e) => {
                if (!sent && e.Request.Uri == url && e.Request.Method == "GET" &&
                    e.ResourceContext == CoreWebView2WebResourceContext.Document)
                    sent = true;
                else
                    e.Response = env.CreateWebResourceResponse(null, 403, "Denied", "");
            };
            view.WebResourceResponseReceived += async (s, e) => {
                if (e.Request.Uri != url || receiving) return;
                receiving = true;
                try
                {
                    var response = e.Response;
                    int code = response.StatusCode;
                    if (code == 301 || code == 302 || code == 303 || code == 307 || code == 308) {
                        WriteResponse(code, response.Headers.GetHeader("Location"), null);
                        return;
                    }
                    if (code != 200) { WriteResponse(code, "", null); return; }
                    string media = response.Headers.GetHeader("Content-Type").Replace('\t', ' ');
                    if (!Regex.IsMatch(media.Split(';')[0].Trim().ToLowerInvariant(),
                        @"^(text/(html|plain|markdown|csv|xml)|application/(xhtml\+xml|json|xml|pdf))$")) return;
                    long length;
                    if (response.Headers.Contains("Content-Length") &&
                        long.TryParse(response.Headers.GetHeader("Content-Length"), out length)
                        && length > Limit) return;
                    using (Stream input = await response.GetContentAsync())
                    using (var buffer = new MemoryStream())
                    {
                        byte[] block = new byte[32768];
                        int n;
                        while ((n = input.Read(block, 0, block.Length)) > 0) {
                            if (buffer.Length + n > Limit) return;
                            buffer.Write(block, 0, n);
                        }
                        if (buffer.Length == 0) return;
                        // Preserve the site's own script restrictions when rendering the same document later.
                        if (response.Headers.Contains("Content-Security-Policy")) {
                            string csp = response.Headers.GetHeader("Content-Security-Policy").Replace('\t', ' ');
                            if (csp.Length > 2048) csp = "script-src 'none'";
                            media += "\t" + Convert.ToBase64String(Encoding.UTF8.GetBytes(csp));
                        }
                        WriteResponse(code, media, buffer);
                    }
                }
                catch (Exception) { result = 1; }
                finally { Application.ExitThread(); }
            };
            view.NavigationCompleted += (s, e) => {
                if (!e.IsSuccess && !receiving) Application.ExitThread();
            };
            view.Navigate(url);
        }
        catch (Exception) { Application.ExitThread(); }
    }

    [STAThread]
    static int Main(string[] args)
    {
        if (args.Length != 2) return 1;
        bool render = args[1] == "render";
        IPAddress ip = null;
        if (!render && (!IPAddress.TryParse(args[1], out ip)
            || IPAddress.IsLoopback(ip) || ip.IsIPv4MappedToIPv6)) return 1;
        string address = render ? "" : ip.AddressFamily == System.Net.Sockets.AddressFamily.InterNetworkV6
            ? "[" + ip + "]" : ip.ToString();
        // No URL, request headers or other user data on the command line.
        string host = Console.ReadLine();
        string url = Console.ReadLine();
        Uri u;
        if (host == null || host.Length > 253 || url == null || url.Length > 2048 ||
            !Uri.TryCreate(url, UriKind.Absolute, out u) || (u.Scheme != "http" && u.Scheme != "https")
            || !u.IsDefaultPort || u.UserInfo != "" || u.Fragment != "" ||
            u.Host.Trim('[', ']') != host || url.IndexOf('\\') >= 0) return 1;
        if (render && u.Scheme != "https") return 1;
        IPAddress literal;
        if (IPAddress.TryParse(host, out literal)) {
            if (!render && !literal.Equals(ip)) return 1;
            if (!render) host = address;
        } else if (!Regex.IsMatch(host, @"\A[a-z0-9.-]+\z") || host.IndexOf('.') < 0) return 1;
        Application.SetUnhandledExceptionMode(UnhandledExceptionMode.ThrowException);
        try {
            DynamicPage page = render ? new DynamicPage(u) : null;
            using (var window = new Form())
            using (var timer = new Timer { Interval = 11500 })
            {
                var handle = window.Handle;
                timer.Tick += (s, e) => Application.ExitThread();
                timer.Start();
                window.BeginInvoke((Action)(() => Open(handle, args[0], address, host, url, page)));
                Application.Run();
                if (controller != null) controller.Close();
            }
        }
        catch (Exception) { return 1; }
        return render ? DynamicPage.ExitCode : result;
    }
}
