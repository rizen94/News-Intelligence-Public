/**
 * Situations index — tracked arcs, narrative threads, optional vault cluster hubs.
 */
import React, { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { useV2Domain, withDomainQuery } from '../../hooks/useV2Domain';
import {
  fetchSituations,
  type SituationCard,
} from '../../services/readerApi';

function SituationUnit({
  card,
  kicker,
  domain,
  metaExtra,
  index,
}: {
  card: SituationCard;
  kicker: string;
  domain: string;
  metaExtra?: string;
  index: number;
}) {
  const href = card.href ? withDomainQuery(card.href, domain) : null;
  const tier =
    index === 0
      ? 'v2-story-unit--hero'
      : index < 3
        ? 'v2-story-unit--lead'
        : 'v2-story-unit--secondary';
  const title = card.title || `#${card.id}`;

  return (
    <article key={`${card.surface_kind}-${card.id}`} className={`v2-story-unit ${tier}`}>
      <div className='v2-story-kicker'>{kicker}</div>
      <h2 className='v2-story-headline'>
        {href ? <Link to={href}>{title}</Link> : <span>{title}</span>}
      </h2>
      {card.dek ? <p className='v2-story-dek'>{card.dek}</p> : null}
      <div className='v2-story-meta'>
        {metaExtra ? <span>{metaExtra}</span> : null}
        {card.updated_at ? (
          <>
            {metaExtra ? (
              <span className='v2-meta-sep' aria-hidden='true'>
                ·
              </span>
            ) : null}
            <span>Updated {String(card.updated_at).slice(0, 10)}</span>
          </>
        ) : card.created_at ? (
          <span>Added {String(card.created_at).slice(0, 10)}</span>
        ) : null}
      </div>
    </article>
  );
}

export default function SituationsPage() {
  const domain = useV2Domain();
  const [tracked, setTracked] = useState<SituationCard[]>([]);
  const [narratives, setNarratives] = useState<SituationCard[]>([]);
  const [hubs, setHubs] = useState<SituationCard[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(true);

  useEffect(() => {
    let cancelled = false;
    setPending(true);
    setError(null);
    fetchSituations(domain)
      .then(res => {
        if (cancelled) return;
        setTracked(res.tracked_events || []);
        setNarratives(res.narratives || []);
        setHubs(res.vault_hubs || []);
      })
      .catch(err => {
        if (!cancelled) setError(err?.message || 'Failed to load situations');
      })
      .finally(() => {
        if (!cancelled) setPending(false);
      });
    return () => {
      cancelled = true;
    };
  }, [domain]);

  const empty =
    !pending &&
    !error &&
    tracked.length === 0 &&
    narratives.length === 0 &&
    hubs.length === 0;

  return (
    <div>
      <p className='v2-section-label'>Situations</p>
      <h1
        style={{
          fontFamily: 'var(--v2-font-display)',
          fontSize: '2rem',
          margin: '0 0 0.5rem',
        }}
      >
        Living situations
      </h1>
      <p style={{ color: 'var(--v2-ink-muted)', maxWidth: '40rem' }}>
        Tracked events and narrative threads for ongoing arcs
        {domain ? ` in ${domain}` : ''}. Cluster hubs appear when vault
        indexing has live member episodes.
      </p>
      <div className='v2-hero-rule' />

      {error ? <p className='v2-empty'>{error}</p> : null}
      {pending ? <p className='v2-empty'>Loading…</p> : null}
      {empty ? (
        <p className='v2-empty'>
          No tracked events or narratives yet
          {domain ? ` for ${domain}` : ''}.
        </p>
      ) : null}

      {tracked.length > 0 ? (
        <>
          <h2 className='v2-section-label' style={{ marginTop: '1.5rem' }}>
            Tracked events
          </h2>
          <div className='v2-cascade'>
            {tracked.map((c, i) => (
              <SituationUnit
                key={`te-${c.id}`}
                card={c}
                kicker={`Tracked · ${c.event_type || 'event'}${c.arc_state ? ` · ${c.arc_state}` : ''}`}
                domain={domain}
                metaExtra={c.arc_state ? `Arc: ${c.arc_state}` : undefined}
                index={i}
              />
            ))}
          </div>
        </>
      ) : null}

      {narratives.length > 0 ? (
        <>
          <h2 className='v2-section-label' style={{ marginTop: '1.5rem' }}>
            Narratives
          </h2>
          <div className='v2-cascade'>
            {narratives.map((c, i) => (
              <SituationUnit
                key={`nt-${c.id}`}
                card={c}
                kicker='Narrative thread'
                domain={domain}
                metaExtra={
                  c.article_count != null
                    ? `${c.article_count} articles in episode`
                    : undefined
                }
                index={i}
              />
            ))}
          </div>
        </>
      ) : null}

      {hubs.length > 0 ? (
        <>
          <h2 className='v2-section-label' style={{ marginTop: '1.5rem' }}>
            Cluster hubs
          </h2>
          <div className='v2-cascade'>
            {hubs.map((c, i) => (
              <SituationUnit
                key={`hub-${c.id}`}
                card={c}
                kicker='Vault situation'
                domain={domain}
                metaExtra={
                  c.active_member_count != null
                    ? `${c.active_member_count} member episodes`
                    : undefined
                }
                index={i}
              />
            ))}
          </div>
        </>
      ) : null}
    </div>
  );
}