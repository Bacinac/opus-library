<script lang="ts">
	import { t } from '#lib/i18n/index.js';
	import { Button, Dialog, Tag, formatBytes, formatNumber, json, plural, request, toasts } from '#lib/kit/index.js';
	import ReleaseList from '#lib/core/ReleaseList.svelte';

	type Release = {
		channel: string;
		title: string;
		size: number;
		protocol: string;
		seeders: number | null;
		indexer: string;
		guid: string;
		score: number;
		resolution: string;
		source: string;
		video_codec: string;
		subs_hint: boolean;
		audio_codec: string;
		audio_channels: string;
		hdr: string;
		mbps: number | null;
		age_days: number | null;
		payload: number | null;
		declared: string;
		standing: '' | 'held' | 'coming' | 'failed';
		ref: Record<string, unknown>;
	};

	let {
		base,
		title,
		onclose,
		ongrabbed
	}: { base: string; title: string; onclose: () => void; ongrabbed: () => void } = $props();

	let releases = $state<Release[]>([]);
	let loading = $state(true);
	let failed = $state(false);
	let grabbing = $state(false);
	const best = $derived(releases.findIndex((r) => !r.standing));

	async function load() {
		loading = true;
		failed = false;
		const got = await request<Release[]>(`${base}/releases`);
		loading = false;
		if (got) releases = got;
		else failed = true;
	}

	$effect(() => {
		load();
	});

	async function grab(release: Release) {
		if (grabbing) return;
		grabbing = true;
		const started = await request(`${base}/grab`, json(release));
		grabbing = false;
		if (!started) return;
		toasts.success(t('picker.grabStarted', { release: release.title }));
		ongrabbed();
		onclose();
	}

	async function auto() {
		if (grabbing) return;
		grabbing = true;
		const said = await request<{ release: string }>(`${base}/search`, { method: 'POST' }, {
			on: { 404: () => toasts.info(t('picker.empty')) }
		});
		grabbing = false;
		if (!said) return;
		toasts.success(t('picker.grabStarted', { release: said.release }));
		ongrabbed();
		onclose();
	}
</script>

<Dialog title={t('picker.heading')} subtitle={title} size="wide" {onclose}>
	{#snippet actions()}
		<Button onclick={auto} disabled={grabbing}>{t('picker.auto')}</Button>
	{/snippet}
	<ReleaseList
		{releases}
		{loading}
		{failed}
		words={{
			loading: t('picker.loading'),
			failed: t('picker.searchError'),
			empty: t('picker.empty'),
			count: plural(releases.length, 'picker.count.one', 'picker.count.few', 'picker.count.many'),
			score: t('picker.score')
		}}
		key={(r, i) => r.title + i}
		quality={(r) => r.resolution || '—'}
		title={(r) => r.title}
		score={(r) => r.score}
		taken={(r) => !!r.standing}
		busy={grabbing}
		onpick={grab}
	>
		{#snippet meta(r, i)}
			{#if r.standing === 'held'}
				<Tag>{t('picker.held')}</Tag>
			{:else if r.standing === 'coming'}
				<Tag tone="busy">{t('picker.coming')}</Tag>
			{:else if r.standing === 'failed'}
				<Tag tone="err" title={t('picker.failedHint')}>{t('picker.failed')}</Tag>
			{:else if i === best}
				<Tag tone="ok">{t('picker.best')}</Tag>
			{/if}
			<Tag tone={r.protocol === 'torrent' ? 'warn' : 'busy'}>{r.protocol}</Tag>
			{#if r.subs_hint}
				<Tag tone="busy" title={t('picker.subsHint')}>{t('picker.subs')}</Tag>
			{/if}
			{#if r.hdr}<Tag>{r.hdr.toUpperCase()}</Tag>{/if}
			{#if r.source}<span class="dim">{r.source}</span>{/if}
			{#if r.video_codec}<span class="dim">{r.video_codec}</span>{/if}
			{#if r.audio_codec}
				<span class="dim">
					{r.audio_codec}{r.audio_channels ? ` ${r.audio_channels}` : ''}
				</span>
			{/if}
			<span class="dim" title={r.payload ? t('picker.declared') : ''}>
				{r.payload || r.size ? formatBytes(r.payload || r.size) : '—'}
			</span>
			{#if r.declared === 'archive'}
				<Tag tone="err">{t('picker.packed')}</Tag>
			{:else if r.declared === 'unreadable'}
				<Tag tone="err">{t('picker.noVideo')}</Tag>
			{/if}
			{#if r.mbps}
				<span class="dim" title={t('picker.bitrate')}>{formatNumber(r.mbps)} Mbps</span>
			{/if}
			{#if r.protocol === 'torrent'}
				<span class="dim" title={t('picker.seeders', { n: formatNumber(r.seeders ?? 0) })}>
					▲ {formatNumber(r.seeders ?? 0)}
				</span>
			{/if}
			{#if r.indexer}<span class="dim indexer">{r.indexer}</span>{/if}
		{/snippet}
	</ReleaseList>
</Dialog>

<style>
	.dim {
		color: var(--muted);
	}
	.indexer {
		font-style: italic;
	}
</style>
