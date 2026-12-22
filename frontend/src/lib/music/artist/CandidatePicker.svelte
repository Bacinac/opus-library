<script lang="ts">
	// Every candidate any enabled channel finds for one album, unfiltered —
	// nothing dropped for a zero match, a ceiling, or a missing DSD word in its
	// title, because the reason this is open at all is that the automatic grab
	// already tried and none of that was good enough on its own. Grabbing here
	// is stateless: the row picked round-trips its own channel/title/ref back
	// to /grab, the same shape the video picker already uses.

	import { t } from '#lib/i18n/index.js';
	import { Dialog, Picks, Tag, formatBytes, json, plural, request, toasts } from '#lib/kit/index.js';
	import ReleaseList from '#lib/core/ReleaseList.svelte';
	import { offeredQuality } from '#lib/music/quality.js';
	import type { OfferedQuality } from '#lib/music/types.js';

	type Candidate = {
		channel: string;
		title: string;
		ref: Record<string, unknown>;
		score: number;
		completeness: number;
		multi_album: boolean;
		whole_album: boolean;
		size: number | null;
		quality: OfferedQuality;
	};
	type Mode = 'full' | 'replace' | 'surround' | 'dsd';

	let {
		releaseId,
		title,
		onclose,
		ongrabbed
	}: { releaseId: number; title: string; onclose: () => void; ongrabbed: () => void } = $props();

	let candidates = $state<Candidate[]>([]);
	let loading = $state(true);
	let failed = $state(false);
	let grabbing = $state(false);
	let mode = $state<Mode>('full');
	const MODES = $derived([
		{ key: 'full', label: t('musicPicker.modeFull') },
		{ key: 'replace', label: t('musicPicker.modeReplace') },
		{ key: 'surround', label: t('musicPicker.modeSurround') },
		{ key: 'dsd', label: t('musicPicker.modeDsd') }
	]);

	async function load() {
		loading = true;
		failed = false;
		const got = await request<{ candidates: Candidate[] }>(
			`/api/music/releases/${releaseId}/candidates`
		);
		loading = false;
		if (got) candidates = got.candidates;
		else failed = true;
	}

	$effect(() => {
		load();
	});

	async function grab(c: Candidate) {
		if (grabbing) return;
		grabbing = true;
		const started = await request(
			`/api/music/releases/${releaseId}/grab`,
			json({ channel: c.channel, title: c.title, ref: c.ref, mode, multi_album: c.multi_album })
		);
		grabbing = false;
		if (!started) return;
		toasts.success(t('musicPicker.grabStarted', { title: c.title }));
		ongrabbed();
		onclose();
	}
</script>

<Dialog title={t('musicPicker.heading')} subtitle={title} size="wide" {onclose}>
	{#snippet actions()}
		<span class="mode">
			<span class="dim">{t('musicPicker.mode')}</span>
			<Picks small picks={MODES} chosen={[mode]} onpick={(key) => (mode = key as Mode)} />
		</span>
	{/snippet}
	<ReleaseList
		releases={candidates}
		{loading}
		{failed}
		words={{
			loading: t('musicPicker.loading'),
			failed: t('musicPicker.searchError'),
			empty: t('musicPicker.empty'),
			count: plural(candidates.length, 'musicPicker.count.one', 'musicPicker.count.few', 'musicPicker.count.many'),
			score: t('musicPicker.score')
		}}
		key={(c, i) => c.channel + c.title + i}
		quality={(c) => offeredQuality(c.quality)}
		title={(c) => c.title}
		score={(c) => c.score}
		busy={grabbing}
		onpick={grab}
	>
		{#snippet meta(c, i)}
			{#if i === 0}<Tag tone="ok">{t('musicPicker.best')}</Tag>{/if}
			<Tag tone="busy">{c.channel}</Tag>
			{#if c.completeness === 0}
				<Tag tone="warn" title={t('musicPicker.unmatchedTitle')}>
					{t('musicPicker.unmatched')}
				</Tag>
			{/if}
			{#if c.multi_album}
				<Tag tone="warn" title={t('musicPicker.multiAlbumTitle')}>
					{t('musicPicker.multiAlbum')}
				</Tag>
			{/if}
			<span class="dim">{c.size ? formatBytes(c.size) : '—'}</span>
		{/snippet}
	</ReleaseList>
</Dialog>

<style>
	.mode {
		display: flex;
		align-items: center;
		gap: 0.4rem;
		font-size: var(--fs-s);
	}
	.dim {
		color: var(--muted);
	}
</style>
