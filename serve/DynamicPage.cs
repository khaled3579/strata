// Render one HTML response in a fresh, hidden InPrivate process. All responses
// are synthetic. No browser request, cookie or authorization header is forwarded.
using Microsoft.Web.WebView2.Core;
using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Windows.Forms;

internal sealed class DynamicPage
{
    // A non-resolving proxy is a backstop for requests outside the interception
    // API. The isolated process cannot resolve even the proxy's reserved name.
    internal const string NetworkIsolation = "--disable-background-networking --disable-quic " +
        "--host-resolver-rules=\"MAP * ~NOTFOUND\" --proxy-server=http://offline.invalid:9 " +
        "--proxy-bypass-list=\"<-loopback>\" --force-webrtc-ip-handling-policy=disable_non_proxied_udp";
    const string Headers = "Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n" +
        "X-Content-Type-Options: nosniff\r\n";
    const string Policy = "Content-Security-Policy: default-src 'none'; sandbox allow-scripts allow-same-origin; " +
        "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; " +
        "worker-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'self'; form-action 'none'\r\n" +
        "Permissions-Policy: camera=(), microphone=(), geolocation=(), clipboard-read=(), clipboard-write=(), " +
        "payment=(), usb=(), display-capture=(), serial=(), bluetooth=(), hid=()\r\n" +
        "X-DNS-Prefetch-Control: off\r\n";
    readonly Uri target;
    readonly byte[] html;
    readonly string extraPolicy;
    bool started, served;
    int requests;
    readonly Stopwatch activity = new Stopwatch();
    internal static int ExitCode = 1;

    internal DynamicPage(Uri url)
    {
        target = url;
        string original = Encoding.UTF8.GetString(Convert.FromBase64String(Console.ReadLine()));
        if (original.Length > 16384 || Regex.IsMatch(original, @"[^\x20-\x7e]")) throw new InvalidDataException();
        extraPolicy = original == "" ? "" : "Content-Security-Policy: " + original + "\r\n";
        html = Convert.FromBase64String(Console.ReadLine());
        if (html.Length == 0 || html.Length > 5 * 1024 * 1024) throw new InvalidDataException();
    }

    CoreWebView2WebResourceResponse Resource(CoreWebView2Environment env, CoreWebView2WebResourceRequestedEventArgs e)
    {
        var req = e.Request;
        Uri u;
        if (req.Method != "GET" || req.Uri.Length > 2048 || !Uri.TryCreate(req.Uri, UriKind.Absolute, out u)
            || u.Scheme != "https" || !u.IsDefaultPort || u.Host != target.Host || u.UserInfo != ""
            || Regex.IsMatch(req.Uri, @"[^\x21-\x7e]")) return null;
        if (!served && e.ResourceContext == CoreWebView2WebResourceContext.Document && u == target) {
            served = true;
            activity.Restart();
            return env.CreateWebResourceResponse(new MemoryStream(html, false), 200, "OK",
                "Content-Type: text/html; charset=utf-8\r\n" + Headers + Policy + extraPolicy);
        }
        if (!served || requests >= 20) return null;
        string kind;
        switch (e.ResourceContext) {
            case CoreWebView2WebResourceContext.Script: kind = "script"; break;
            case CoreWebView2WebResourceContext.Stylesheet: kind = "style"; break;
            case CoreWebView2WebResourceContext.Fetch:
            case CoreWebView2WebResourceContext.XmlHttpRequest: kind = "data"; break;
            default: return null;
        }
        // Synchronous, bounded exchange on the WebView thread. Python enforces
        // the aggregate deadline, byte count, MIME and public HTTPS origin.
        requests++;
        Console.WriteLine("GET " + kind + " " + req.Uri);
        Console.Out.Flush();
        string line = Console.ReadLine();
        if (String.IsNullOrEmpty(line)) return null;
        int space = line.IndexOf(' ');
        if (space < 1 || space > 100) return null;
        string mime = line.Substring(0, space);
        if (!Regex.IsMatch(mime, @"\A[a-z0-9.+/-]+\z")) return null;
        byte[] bytes = Convert.FromBase64String(line.Substring(space + 1));
        if (bytes.Length > 5 * 1024 * 1024) return null;
        activity.Restart();
        return env.CreateWebResourceResponse(new MemoryStream(bytes, false), 200, "OK",
            Headers + "Content-Type: " + mime + "; charset=utf-8\r\n");
    }

    internal async Task Render(CoreWebView2Environment env, CoreWebView2 view)
    {
        view.NavigationStarting += (s, e) => {
            if (started || e.IsRedirected || e.Uri != target.AbsoluteUri) e.Cancel = true;
            else started = true;
        };
        view.WebResourceRequested += (s, e) => {
            var denied = env.CreateWebResourceResponse(null, 403, "Denied", Headers);
            e.Response = denied;
            try { e.Response = Resource(env, e) ?? denied; }
            catch (Exception) { e.Response = denied; }
        };
        view.ScriptDialogOpening += (s, e) => { /* Do not approve prompts or confirmation dialogs. */ };
        view.ProcessFailed += (s, e) => Application.ExitThread();
        view.NavigationCompleted += async (s, e) => {
            if (!served || !e.IsSuccess) { Application.ExitThread(); return; }
            try { await Capture(view); }
            catch (Exception) { ExitCode = 1; }
            finally { Application.ExitThread(); }
        };
        // Disable browser capabilities unrelated to reading before any site script.
        await view.AddScriptToExecuteOnDocumentCreatedAsync(@"(() => {
            for (const key of ['RTCPeerConnection','webkitRTCPeerConnection','RTCDataChannel','WebSocket',
              'WebTransport','EventSource','Worker','SharedWorker','open','showOpenFilePicker',
              'showSaveFilePicker','showDirectoryPicker','alert','confirm','prompt']) {
                try { Object.defineProperty(window, key, { value: undefined, configurable: false }); } catch {}
            }
            for (const key of ['sendBeacon','clipboard','mediaDevices','serviceWorker','geolocation','share']) {
                try { Object.defineProperty(navigator, key, { value: undefined, configurable: false }); } catch {}
            }
        })()");
        view.Settings.IsScriptEnabled = true;
        view.Navigate(target.AbsoluteUri);
    }

    static readonly string Extract = @"(() => {
        const visible = n => n && n.getClientRects().length && getComputedStyle(n).visibility !== 'hidden';
        const main = Array.from(document.querySelectorAll('main, [role=main]')).find(visible);
        const article = document.querySelectorAll('article');
        const node = main && main.innerText.trim().length > 40 ? main :
            article.length === 1 && visible(article[0]) ? article[0] : document.body;
        const text = node ? node.innerText.trim() : '';
        return { title: document.title.slice(0,200), text: text.slice(0,300000), partial: text.length > 300000 };
    })()";

    async Task Capture(CoreWebView2 view)
    {
        string previous = null;
        var clock = Stopwatch.StartNew();
        int same = 0;
        do {
            await Task.Delay(260);
            string value = await view.ExecuteScriptAsync(Extract);
            if (value == null || value.Length > 2100000) return;
            same = value == previous ? same + 1 : 0;
            previous = value;
            if (clock.ElapsedMilliseconds >= 1350 && activity.ElapsedMilliseconds >= 900 && same >= 3 &&
                value.Length > 115 && !Regex.IsMatch(value, @"loading|please wait|جار.{0,3} التحميل", RegexOptions.IgnoreCase))
                break;
        } while (clock.ElapsedMilliseconds < 4800);
        if (previous == null) return;
        Console.WriteLine("TEXT " + Convert.ToBase64String(Encoding.UTF8.GetBytes(previous)));
        Console.Out.Flush();
        ExitCode = 0;
    }
}
