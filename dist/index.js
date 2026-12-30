(function (deckyFrontendLib, React) {
  'use strict';

  const { PanelSection, PanelSectionRow, ToggleField, SliderField, ButtonItem, ConfirmModal, showModal, staticClasses } = deckyFrontendLib;
  const h = React.createElement;

  const rpc = (serverAPI, method, args) =>
    serverAPI.callPluginMethod(method, args || {}).then((r) => {
      if (r.success) return r.result;
      throw new Error(String(r.result));
    });

  function Content(props) {
    const serverAPI = props.serverAPI;
    const [status, setStatus] = React.useState(null);
    const [busy, setBusy] = React.useState(false);
    const [slider, setSlider] = React.useState(100);
    const [report, setReport] = React.useState(null);
    const timer = React.useRef(null);

    const call = (method, args) => rpc(serverAPI, method, args);
    const fail = (e) => setStatus((s) => Object.assign({}, s || {}, { enabled: false, hardware: null, error: e.message }));
    const refresh = () => call('get_status').then(setStatus).catch(fail);

    React.useEffect(() => { refresh(); }, []);
    React.useEffect(() => { if (status && status.mode === 'sysfs') setSlider(status.threshold); }, [status && status.threshold, status && status.mode]);
    React.useEffect(() => () => { if (timer.current) clearTimeout(timer.current); }, []);

    const installing = !!(status && status.install && status.install.running);
    React.useEffect(() => {
      if (!installing) return undefined;
      const id = setInterval(refresh, 2000);
      return () => clearInterval(id);
    }, [installing]);

    const run = (method, args) => {
      setBusy(true);
      call(method, args).then(setStatus).catch(fail).then(() => setBusy(false));
    };

    const onToggle = (value) => run('set_limit', { enabled: value });
    const onUnlock = (value) => run('set_unlocked', { unlocked: value });
    const onSlide = (v) => {
      setSlider(v);
      if (timer.current) clearTimeout(timer.current);
      timer.current = setTimeout(() => run('set_threshold', { threshold: v }), 700);
    };

    const onCheck = () => {
      setBusy(true);
      setReport({ title: 'Checking...', lines: [] });
      call('check_acpi').then((r) => {
        setStatus(r);
        const c = r.check || { ok: false, steps: [], hint: '' };
        setReport({
          title: (c.ok ? 'OK: ' : 'Problem: ') + c.hint,
          bad: !c.ok,
          lines: (c.steps || []).map((x) => (x.ok ? '[ok] ' : '[no] ') + x.name + (x.detail ? ': ' + x.detail : '')),
        });
      }).catch((e) => setReport({ title: 'Check failed: ' + e.message, bad: true, lines: [] }))
        .then(() => setBusy(false));
    };
    const onDiag = () => {
      setBusy(true);
      setReport({ title: 'Collecting...', lines: [] });
      call('run_diagnostics').then((r) => {
        setStatus(r);
        const d = r.diagnostics || { path: null, summary: [] };
        setReport({
          title: d.path ? 'Saved to ' + d.path : 'Could not save diagnostics',
          bad: !d.path,
          lines: d.summary || [],
        });
      }).catch((e) => setReport({ title: 'Diagnostics failed: ' + e.message, bad: true, lines: [] }))
        .then(() => setBusy(false));
    };

    const doInstall = () => call('start_install').then(setStatus).catch(fail);
    const onInstall = () => {
      if (typeof showModal === 'function' && ConfirmModal) {
        showModal(h(ConfirmModal, {
          strTitle: 'Install acpi_call?',
          strDescription: 'This temporarily unlocks the SteamOS system partition, installs kernel headers, build tools and the acpi_call module, then locks it again. It needs internet and takes several minutes. A SteamOS update will remove it again.',
          strOKButtonText: 'Install',
          onOK: doInstall,
        }));
      } else {
        doInstall();
      }
    };

    const inst = status && status.install;
    const sysfs = !!(status && status.mode === 'sysfs');
    const mono = { fontFamily: 'monospace', fontSize: '10px', whiteSpace: 'pre-wrap', wordBreak: 'break-all', opacity: 0.8 };

    let hw = 'Firmware state: unknown';
    if (status) {
      if (sysfs && status.hardware_threshold != null) hw = 'Firmware limit: ' + (status.hardware_threshold >= 100 ? 'off' : status.hardware_threshold + '%');
      else if (!sysfs && status.hardware === true) hw = 'Firmware reports: limit ON';
      else if (!sysfs && status.hardware === false) hw = 'Firmware reports: limit OFF';
    }

    const diag = status ? [
      status.battery && status.battery.capacity != null ? 'Battery ' + status.battery.capacity + '%' + (status.battery.status ? ' (' + status.battery.status + ')' : '') : null,
      status.ac === true ? 'plugged in' : status.ac === false ? 'on battery' : null,
      status.system && status.system.version ? 'SteamOS ' + status.system.version : null,
      status.system && status.system.kernel ? status.system.kernel : null,
    ].filter(Boolean).join(' · ') : '';

    const limitControl = sysfs && SliderField
      ? h(SliderField, {
          label: 'Charge limit',
          description: status ? hw + ' (100% = off)' : 'Loading...',
          value: slider, min: 50, max: 100, step: 5, notchCount: 11,
          showValue: true, valueSuffix: '%',
          disabled: busy || installing || !status,
          onChange: onSlide,
        })
      : h(ToggleField, {
          label: 'Limit charge to 80%',
          description: status ? (status.module_missing ? 'Needs the acpi_call module (see below)' : hw) : 'Loading...',
          checked: !!(status && status.enabled),
          disabled: busy || installing || !status || !!status.module_missing,
          onChange: onToggle,
        });

    return h('div', null,
      h(PanelSection, { title: 'Battery' },
        h(PanelSectionRow, null, limitControl),
        diag ? h(PanelSectionRow, null, h('div', { style: { fontSize: '11px', opacity: 0.7 } }, diag)) : null,
        status && status.error && !status.module_missing
          ? h(PanelSectionRow, null,
              h('div', { style: { color: '#ff7b7b', fontSize: '12px', whiteSpace: 'pre-wrap' } }, status.error))
          : null),

      h(PanelSection, { title: 'System' },
        h(PanelSectionRow, null,
          h(ToggleField, {
            label: 'Unlock system partition',
            description: !status ? 'Loading...'
              : status.readonly === null ? 'State unknown'
              : status.readonly ? 'Locked (read-only, the default)'
              : 'UNLOCKED. Lock it again when you are done.',
            checked: !!(status && status.readonly === false),
            disabled: busy || installing || !status || status.readonly === null,
            onChange: onUnlock,
          }))),

      h(PanelSection, { title: 'Diagnostics' },
        h(PanelSectionRow, null,
          h(ButtonItem, {
            layout: 'below', disabled: busy || installing, onClick: onCheck,
            description: 'Re-detect acpi_call and show why it is or is not working.',
          }, 'Check acpi_call')),
        h(PanelSectionRow, null,
          h(ButtonItem, {
            layout: 'below', disabled: busy || installing, onClick: onDiag,
            description: 'Save a report file to attach to bug reports.',
          }, 'Save diagnostics')),
        report
          ? h(PanelSectionRow, null,
              h('div', null,
                h('div', { style: { fontSize: '12px', color: report.bad ? '#ff7b7b' : undefined, wordBreak: 'break-all' } }, report.title),
                report.lines && report.lines.length
                  ? h('div', { style: mono }, report.lines.join('\n')) : null))
          : null),

      status && (status.module_missing || installing || (inst && inst.ok === false))
        ? h(PanelSection, { title: 'acpi_call module' },
            h(PanelSectionRow, null,
              h(ButtonItem, {
                layout: 'below',
                disabled: installing,
                onClick: onInstall,
                description: installing ? (inst.step || 'Working...') : 'The charge limit needs this kernel module, which SteamOS does not include.',
              }, installing ? 'Installing...' : 'Install acpi_call')),
            inst && inst.step && !installing
              ? h(PanelSectionRow, null,
                  h('div', { style: { fontSize: '12px', color: inst.ok === false ? '#ff7b7b' : undefined } }, inst.step))
              : null,
            inst && inst.log && inst.log.length
              ? h(PanelSectionRow, null, h('div', { style: mono }, inst.log.join('\n')))
              : null)
        : null);
  }

  const icon = h('svg', { width: '1em', height: '1em', viewBox: '0 0 24 24', fill: 'currentColor' },
    h('path', { d: 'M16 4h-1.5V2h-5v2H8a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h8a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2zm0 16H8V9h8v11z' }));

  return (serverApi) => {
    // Background watchdog: runs while Decky is loaded, even with the menu closed.
    // Warns (once per problem) when the limit can't be applied, e.g. after a
    // SteamOS update removed acpi_call.
    let lastKey = null;
    const check = () => rpc(serverApi, 'get_status').then((s) => {
      let key = null;
      let msg = null;
      if (s.install && s.install.running) return;
      if (s.enabled && s.module_missing) {
        key = 'module';
        msg = 'acpi_call is missing (SteamOS update?), so the charge limit is NOT being applied. Open Charge Limit to reinstall it.';
      } else if (s.enabled && s.error) {
        key = 'err:' + s.error;
        msg = 'Could not apply the charge limit: ' + s.error;
      }
      if (key && key !== lastKey) {
        try { serverApi.toaster.toast({ title: 'Charge Limit', body: msg }); } catch (e) { /* ignore */ }
      }
      lastKey = key;
    }).catch(() => {});
    const first = setTimeout(check, 45000);
    const iv = setInterval(check, 120000);

    return {
      title: h('div', { className: staticClasses.Title }, 'Charge Limit'),
      content: h(Content, { serverAPI: serverApi }),
      icon: icon,
      onDismount() { clearTimeout(first); clearInterval(iv); },
    };
  };
})(DFL, SP_REACT);
