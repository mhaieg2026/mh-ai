import 'package:flutter/material.dart';
import 'package:webview_flutter/webview_flutter.dart';

/// MH AI on the phone is the site itself, in a native shell.
///
/// Every feature lives in the web app (conversations, the sidebar, tasks,
/// accounts), so a wrapper means a new feature reaches the phone the moment it
/// is deployed, with no second app to keep in step.
const String kAppUrl = 'https://mh-ai-dd2a.onrender.com';
const Color kInk = Color(0xFF0E0F12);
const Color kGold = Color(0xFFC9A227);

void main() => runApp(const MhAiApp());

class MhAiApp extends StatelessWidget {
  const MhAiApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'MH AI',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        brightness: Brightness.dark,
        scaffoldBackgroundColor: kInk,
        colorScheme: ColorScheme.fromSeed(
          seedColor: kGold,
          brightness: Brightness.dark,
        ),
      ),
      home: const WebShell(),
    );
  }
}

class WebShell extends StatefulWidget {
  const WebShell({super.key});

  @override
  State<WebShell> createState() => _WebShellState();
}

class _WebShellState extends State<WebShell> {
  late final WebViewController _controller;
  bool _loading = true;
  bool _failed = false;

  @override
  void initState() {
    super.initState();
    _controller = WebViewController()
      ..setJavaScriptMode(JavaScriptMode.unrestricted)
      ..setBackgroundColor(kInk)
      ..setNavigationDelegate(
        NavigationDelegate(
          onPageStarted: (_) {
            if (mounted) setState(() => _loading = true);
          },
          onPageFinished: (_) {
            if (mounted) setState(() => _loading = false);
          },
          onWebResourceError: (error) {
            // Only a failed main-frame load is an error worth showing; a stray
            // sub-resource must not blank the page.
            if (error.isForMainFrame ?? true) {
              if (mounted) setState(() {
                _loading = false;
                _failed = true;
              });
            }
          },
        ),
      )
      ..loadRequest(Uri.parse(kAppUrl));
  }

  void _reload() {
    setState(() {
      _failed = false;
      _loading = true;
    });
    _controller.loadRequest(Uri.parse(kAppUrl));
  }

  @override
  Widget build(BuildContext context) {
    if (_failed) {
      return Scaffold(
        body: Center(
          child: Padding(
            padding: const EdgeInsets.all(28),
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              children: [
                const Icon(Icons.wifi_off_rounded, size: 42, color: kGold),
                const SizedBox(height: 14),
                const Text(
                  'مش قادر أوصل للسيرفر دلوقتي.\nاتأكد من النت وجرّب تاني.',
                  textAlign: TextAlign.center,
                  style: TextStyle(color: Color(0xFFEDEAE3), fontSize: 15, height: 1.7),
                ),
                const SizedBox(height: 16),
                FilledButton(
                  onPressed: _reload,
                  style: FilledButton.styleFrom(backgroundColor: kGold, foregroundColor: kInk),
                  child: const Text('جرّب تاني'),
                ),
              ],
            ),
          ),
        ),
      );
    }
    return Scaffold(
      body: SafeArea(
        child: Stack(
          children: [
            WebViewWidget(controller: _controller),
            if (_loading)
              const Center(
                child: SizedBox(
                  width: 26,
                  height: 26,
                  child: CircularProgressIndicator(strokeWidth: 2.4, color: kGold),
                ),
              ),
          ],
        ),
      ),
    );
  }
}
