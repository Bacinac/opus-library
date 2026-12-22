<script lang="ts" generics="T">
	// The releases a search found for one thing, one press each to take it: the
	// quality it offers, its name, a line of what is known about it and the
	// score it was ranked by. Music and video ask the same question of different
	// sources, so only that line is theirs.

	import type { Snippet } from 'svelte';
	import { Tag, formatNumber } from '#lib/kit/index.js';

	let {
		releases,
		loading,
		failed,
		words,
		key,
		quality,
		title,
		score,
		taken = () => false,
		busy = false,
		onpick,
		meta
	}: {
		releases: T[];
		loading: boolean;
		failed: boolean;
		/** said while searching, when the search failed, when it found nothing,
		 *  how many it found, and what the number on the right is */
		words: { loading: string; failed: string; empty: string; count: string; score: string };
		key: (release: T, index: number) => string;
		quality: (release: T) => string;
		title: (release: T) => string;
		score: (release: T) => number;
		/** a release that cannot be taken again: held, on its way */
		taken?: (release: T) => boolean;
		busy?: boolean;
		onpick: (release: T) => void;
		meta: Snippet<[T, number]>;
	} = $props();
</script>

{#if loading}
	<p class="note">{words.loading}</p>
{:else if failed}
	<p class="note failed">{words.failed}</p>
{:else if releases.length === 0}
	<p class="note">{words.empty}</p>
{:else}
	<p class="count">{words.count}</p>
	<ul>
		{#each releases as release, i (key(release, i))}
			<li>
				<button class="release" onclick={() => onpick(release)} disabled={busy || taken(release)}>
					<span class="quality"><Tag>{quality(release)}</Tag></span>
					<span class="main">
						<span class="title">{title(release)}</span>
						<span class="meta">{@render meta(release, i)}</span>
					</span>
					<span class="score" title={words.score}>{formatNumber(score(release))}</span>
				</button>
			</li>
		{/each}
	</ul>
{/if}

<style>
	.note {
		color: var(--muted);
		padding: 1.5rem 0.5rem;
		text-align: center;
	}
	.note.failed {
		color: var(--danger);
	}
	.count {
		color: var(--muted);
		font-size: var(--fs-s);
		margin: 0 0.5rem 0.6rem;
	}
	ul {
		list-style: none;
		margin: 0;
		padding: 0;
		display: flex;
		flex-direction: column;
		gap: 0.4rem;
	}
	.release {
		width: 100%;
		display: flex;
		align-items: center;
		gap: 0.85rem;
		text-align: left;
		font: inherit;
		padding: 0.55rem 0.75rem;
		border-radius: 9px;
		border: 1px solid var(--border);
		background: var(--bg);
		color: var(--text);
		cursor: pointer;
	}
	.release:hover:not(:disabled) {
		border-color: var(--accent);
		background: var(--surface-2);
	}
	.release:disabled {
		opacity: 0.6;
		cursor: default;
	}
	/* one column for the quality, so every name starts under the one above it */
	.quality {
		flex: none;
		min-width: 3.75rem;
		display: flex;
		justify-content: center;
	}
	.main {
		flex: 1;
		display: flex;
		flex-direction: column;
		gap: 0.3rem;
		min-width: 0;
	}
	.title {
		font-size: var(--fs-m);
		line-height: 1.3;
		overflow-wrap: anywhere;
	}
	.meta {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 0.4rem;
		font-size: var(--fs-s);
	}
	.score {
		flex: none;
		font-size: var(--fs-m);
		font-weight: 700;
		font-variant-numeric: tabular-nums;
		color: var(--muted);
		min-width: 3rem;
		text-align: right;
	}
</style>
