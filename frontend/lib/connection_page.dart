import 'package:flutter/material.dart';

import 'voice_controller.dart';

class ConnectionPage extends StatefulWidget {
  const ConnectionPage({super.key, required this.controller});
  final VoiceController controller;

  @override
  State<ConnectionPage> createState() => _ConnectionPageState();
}

class _ConnectionPageState extends State<ConnectionPage> {
  late final address = TextEditingController(text: widget.controller.baseUrl);
  final phone = TextEditingController();
  final code = TextEditingController();
  bool working = false;
  bool codeRequested = false;

  @override
  void dispose() {
    address.dispose();
    phone.dispose();
    code.dispose();
    super.dispose();
  }

  Future<void> requestCode() async {
    setState(() => working = true);
    await widget.controller.requestOtp(address.text, phone.text);
    if (!mounted) return;
    setState(() {
      working = false;
      codeRequested =
          widget.controller.error == null &&
          widget.controller.authMessage != null;
    });
  }

  Future<void> verifyCode() async {
    setState(() => working = true);
    await widget.controller.verifyOtp(address.text, phone.text, code.text);
    if (!mounted) return;
    setState(() => working = false);
    if (widget.controller.connected && Navigator.canPop(context)) {
      Navigator.pop(context);
    }
  }

  Future<void> disconnectWhatsApp() async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(widget.controller.t('Disconnect WhatsApp Business?')),
        content: Text(
          widget.controller.t(
            'This stops this app from using your connected WhatsApp number.',
          ),
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context, false),
            child: Text(widget.controller.t('Cancel')),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(context, true),
            child: Text(widget.controller.t('Disconnect')),
          ),
        ],
      ),
    );
    if (confirmed != true) return;
    await widget.controller.disconnectWhatsappAccount();
  }

  Future<void> signOut() async {
    setState(() => working = true);
    await widget.controller.disconnect();
    if (!mounted) return;
    setState(() => working = false);
    if (!widget.controller.connected && Navigator.canPop(context)) {
      Navigator.pop(context);
    }
  }

  Widget message(String? value, {bool success = false}) {
    if (value == null || value.isEmpty) return const SizedBox.shrink();
    return Padding(
      padding: const EdgeInsets.only(top: 12),
      child: Text(
        value,
        style: TextStyle(
          color: success
              ? Colors.green.shade800
              : Theme.of(context).colorScheme.error,
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(title: Text(widget.controller.t('Connection settings'))),
    body: Center(
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 600),
        child: ListView(
          padding: const EdgeInsets.all(24),
          children: [
            Text(
              widget.controller.connected
                  ? widget.controller.t('Your doctor account')
                  : widget.controller.t('Sign in to Voice Notes'),
              style: const TextStyle(fontSize: 28, fontWeight: FontWeight.w700),
            ),
            const SizedBox(height: 12),
            if (!widget.controller.connected) ...[
              Text(
                widget.controller.t(
                  'Sign in with your phone number. Your records and WhatsApp account are isolated from other doctors.',
                ),
              ),
              const SizedBox(height: 24),
              TextField(
                controller: address,
                enabled: !working,
                keyboardType: TextInputType.url,
                autocorrect: false,
                enableSuggestions: false,
                decoration: InputDecoration(
                  labelText: widget.controller.t('Server address'),
                  hintText: 'https://voice.example.com',
                ),
              ),
              const SizedBox(height: 16),
              TextField(
                controller: phone,
                enabled: !working,
                keyboardType: TextInputType.phone,
                autofillHints: const [AutofillHints.telephoneNumber],
                decoration: InputDecoration(
                  labelText: widget.controller.t('Phone number with country code'),
                  hintText: '+14165550123',
                ),
              ),
              const SizedBox(height: 16),
              FilledButton(
                onPressed: working ? null : requestCode,
                child: Text(
                  widget.controller.t(
                    working ? 'Sending code…' : 'Send verification code',
                  ),
                ),
              ),
              if (codeRequested) ...[
                const SizedBox(height: 16),
                TextField(
                  controller: code,
                  enabled: !working,
                  keyboardType: TextInputType.number,
                  autofillHints: const [AutofillHints.oneTimeCode],
                  maxLength: 6,
                  decoration: InputDecoration(
                    labelText: widget.controller.t('Verification code'),
                  ),
                ),
                const SizedBox(height: 8),
                FilledButton(
                  onPressed: working ? null : verifyCode,
                  child: Text(
                    widget.controller.t(
                      working ? 'Verifying…' : 'Verify and sign in',
                    ),
                  ),
                ),
              ],
              message(widget.controller.authMessage, success: true),
            ] else ...[
              Card(
                child: ListTile(
                  leading: const Icon(Icons.verified_user_outlined),
                  title: Text(widget.controller.t('Signed in')),
                  subtitle: Text(
                    widget.controller.doctorPhone.isEmpty
                        ? widget.controller.baseUrl
                        : widget.controller.doctorPhone,
                  ),
                ),
              ),
              const SizedBox(height: 16),
              Text(
                widget.controller.t('Your WhatsApp Business account'),
                style: const TextStyle(fontSize: 20, fontWeight: FontWeight.w600),
              ),
              const SizedBox(height: 8),
              Text(
                widget.controller.whatsapp['doctor_account_connected'] == true
                    ? '${widget.controller.t('Connected')}: ${widget.controller.whatsapp['doctor_phone_number']}'
                    : widget.controller.t('No WhatsApp Business number connected.'),
              ),
              const SizedBox(height: 12),
              FilledButton.icon(
                onPressed: working
                    ? null
                    : widget.controller.startWhatsappSignup,
                icon: const Icon(Icons.link),
                label: Text(
                  widget.controller.t('Connect My WhatsApp Business'),
                ),
              ),
              TextButton.icon(
                onPressed: working
                    ? null
                    : widget.controller.refreshWhatsappAccount,
                icon: const Icon(Icons.refresh),
                label: Text(widget.controller.t('Refresh WhatsApp status')),
              ),
              if (widget.controller.whatsapp['doctor_account_connected'] ==
                  true)
                TextButton(
                  onPressed: working ? null : disconnectWhatsApp,
                  child: Text(
                    widget.controller.t('Disconnect WhatsApp Business'),
                  ),
                ),
              const SizedBox(height: 24),
              OutlinedButton(
                onPressed: working ? null : signOut,
                child: Text(widget.controller.t('Sign out')),
              ),
            ],
            message(widget.controller.error),
          ],
        ),
      ),
    ),
  );
}
