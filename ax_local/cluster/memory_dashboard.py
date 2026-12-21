"""Turn-level memory quality using bounded series from the Cognee bridge."""

STATUS_LEGEND = '{{status}}'
PER_MINUTE = '60 * '
POSITIVE_SUFFIX = ' > 0)'
ROUND_OPEN = 'round('
CHANNEL_LEGEND = '{{channel}}'
MODE_LEGEND = '{{mode}}'


def dashboard():
    panels = []

    def rate(metric):
        return 'sum(rate(popot_memory_' + metric + '[$__rate_interval]))'

    def ratio(metric, selector):
        return rate(metric + '{' + selector + '}') + ' / ' + rate(metric)

    def panel(title, expr, unit='short', legend='value', description=''):
        i = len(panels)
        series = [(legend, expr)] if isinstance(expr, str) else expr
        panels.append({'id': i + 1, 'title': title, 'type': 'timeseries',
            'description': description,
            'datasource': {'type': 'prometheus', 'uid': 'popot-prometheus'},
            'targets': [{'refId': chr(65 + j), 'expr': query, 'legendFormat': name}
                        for j, (name, query) in enumerate(series)],
            'fieldConfig': {'defaults': {'unit': unit, 'min': 0}, 'overrides': []}})

    panel('Recall outcomes per minute', '60 * sum by(status) (rate(popot_memory_recalls_total[$__rate_interval]))',
          legend=STATUS_LEGEND)
    panel('Recall latency · p95', 'histogram_quantile(0.95, sum by(le) (rate(popot_memory_recall_seconds_bucket[$__rate_interval])))', 's')
    panel('Recall without failure', ratio('recalls_total', 'status!="failed"'), 'percentunit')
    panel('Empty searches', ratio('recalls_total', 'status="empty"'), 'percentunit')
    panel('Search hits per minute · selection and exclusions',
          '60 * sum by(decision) (rate(popot_memory_records_total[$__rate_interval]))', legend='{{decision}}')
    panel('Requests with selected context', ratio('requests_total', 'context="included"'), 'percentunit')
    panel('Memory characters per request with context',
          rate('context_chars_total') + ' / ' + rate('requests_total{context="included"}'))
    panel('Duplicate search hits', ratio('records_total', 'decision="duplicate"'), 'percentunit')
    panel('Capture outcomes per minute', '60 * sum by(status) (rate(popot_memory_writes_total[$__rate_interval]))',
          legend=STATUS_LEGEND)
    panel('Notes accepted per minute', PER_MINUTE + rate('saved_notes_total'))
    panel('Feedback jobs per minute', '60 * sum by(status) (rate(popot_memory_feedback_total[$__rate_interval]))',
          legend=STATUS_LEGEND)
    panel('Completed turns with memory', ratio('turns_total', 'status="completed"'), 'percentunit')
    panel('Repeated errors within a turn per minute', PER_MINUTE + rate('repeated_errors_total'))
    panel('Records flagged for review per minute', PER_MINUTE + rate('review_flags_total'))
    panel('Memory Health · records by current status',
          'sum by(status) (popot_health_documents)', legend=STATUS_LEGEND)
    panel('Waiting for review · disputed and stale',
          'sum(popot_health_documents{status=~"disputed|stale"})')
    panel('Review decisions per hour · includes reversals',
          'sum by(status) (increase(popot_health_decisions_total{status!="active"}[1h]))', legend=STATUS_LEGEND)
    panel('Search hits excluded per hour',
          'sum(increase(popot_health_events_total{event="filtered"}[1h]))')
    panel('Conflict review and scan events per hour',
          'sum by(event) (increase(popot_health_events_total{event!="filtered"}[1h]))', legend='{{event}}')
    panel('Time since last successful scheduled scan',
          'time() - (popot_health_last_scan_seconds > 0)', 's')
    inventory_start = len(panels)
    panel('Memory inventory · all datasets', [
        ('Documents', 'sum(popot_health_inventory_documents)'),
        ('AX notes', 'sum(popot_health_inventory_notes)')],
        description='Includes held and archived documents. One AX document can contain several notes.')
    panel('Knowledge graph · all nodes', 'sum(popot_health_graph_nodes)', legend='Nodes',
          description='Cognee graph summary at the latest indexing run. A gap means the count is unavailable.')
    panel('Document changes · last hour',
          'round(sum by(change) (increase(popot_health_document_changes_total[1h])))', legend='{{change}}',
          description='Observed creations, deletions and edits. Replacements are a subset of creations. '
                      'The first inventory is the baseline. Events are dated when observed.')
    panel('Deleted documents without a known replacement', 'sum(popot_health_unreplaced_documents)',
          legend='Unmatched deletions',
          description='Outstanding since monitoring started. A linked replacement or restoration of the same ID '
                      'in the same dataset clears one deletion. Unrelated new documents do not clear it.')
    panel('Memory corrections and archives · last hour', [
        ('Source corrections', 'round(sum(increase(popot_health_corrections_total[1h])))'),
        ('Archived', 'round(sum(increase(popot_health_decisions_total{status="archived"}[1h])))')],
        description='Corrections affect AX recall. Archives hide originals. Neither deletes a source document.')
    panel('Time since last complete inventory', 'time() - max(popot_health_inventory_seconds)', 's',
          legend='Age', description='Normally about one minute. Failed reads keep the previous inventory.')

    def by_mode(metric):
        return f'sum by(mode) (increase(popot_memory_mode_{metric}_total[1h]))'

    def per_turn(metric):
        return by_mode(metric) + ' / (' + by_mode('turns') + POSITIVE_SUFFIX

    def channel(metric):
        return f'sum by(channel) (increase(popot_memory_channel_{metric}_total[1h]))'

    requests = channel('requests')
    panel('Searches by channel · last hour', ROUND_OPEN + requests + ')', legend=CHANNEL_LEGEND,
          description='Includes MCP and automatic recall. Multilingual reorders eligible hybrid results.')
    panel('Channel latency · average', channel('seconds') + ' / (' + requests + POSITIVE_SUFFIX, 's', CHANNEL_LEGEND)
    panel('Searches returning eligible sources', channel('nonempty') + ' / (' + requests + POSITIVE_SUFFIX,
          'percentunit', CHANNEL_LEGEND, 'After review filtering and before merging and context limits.')
    panel('Channel errors · last hour', ROUND_OPEN + channel('errors') + ')', legend=CHANNEL_LEGEND)
    panel('Recall modes · automatic searches per hour', ROUND_OPEN + by_mode('turns') + ')', legend=MODE_LEGEND,
          description='Terminal turns in the last hour by requested mode. Hybrid includes degraded searches.')
    panel('Selected sources · last hour', 'round(sum by(source) (increase(popot_memory_selected_total[1h])))',
          legend='{{source}}', description='Both means passage and graph search. All includes lexical BM25 as well.')
    panel('Turns with context sent to the model', per_turn('included'), 'percentunit', MODE_LEGEND,
          'At least one request included selected evidence. This does not prove reliance on it.')
    panel('Average recall latency', by_mode('seconds') + ' / (' + by_mode('timed') + POSITIVE_SUFFIX, 's', MODE_LEGEND)
    panel('Hybrid fallback · last hour', 'round(sum by(reason) (increase(popot_memory_fallback_total[1h])))',
          legend='{{reason}}', description='The named search returned no eligible data, timed out or failed.')
    panel('Failed automatic searches', per_turn('failed'), 'percentunit', MODE_LEGEND)
    panel('Average model tokens per turn', per_turn('tokens'), legend=MODE_LEGEND,
          description='Reported input and output tokens for the entire turn, including work outside recall.')
    panel('Repeated errors per turn', per_turn('repeats'), legend=MODE_LEGEND,
          description='Repeated error messages in the same recorded turn. Task mix varies by mode.')
    panel('Completed turns by recall mode', by_mode('completed') + ' / (' + by_mode('eligible') + POSITIVE_SUFFIX, 'percentunit', MODE_LEGEND,
          'Hourly completion rate excludes waits for user input or publication approval.')
    panel('Inventory failures · last hour', 'round(sum(increase(popot_health_inventory_errors_total[1h])))',
          legend='Failures')
    panel('Passage ratings in Sessions', 'sum by(vote) (popot_memory_ratings)', legend='{{vote}}',
          description='One current rating per turn and passage. Undo removes a rating.')
    panel('Project memory index builds · last 24 hours',
          'round(sum by(stage,status) (increase(popot_memory_index_build_total[24h])))',
          legend='{{stage}} · {{status}}',
          description='Background refreshes across projects. Skipped can mean no lessons yet.')
    panel('Candidates excluded by Memory Health · last hour',
          'sum(increase(popot_memory_candidates_total{decision="excluded"}[1h])) / '
          '(sum(increase(popot_memory_candidates_total{decision!=""}[1h])) > 0)', 'percentunit', 'Excluded',
          'Counts candidates on every review pass, including expanded searches and MCP reads.')
    panel('Model requests by automatic context · last hour',
          'round(sum by(context) (increase(popot_memory_requests_total[1h])))', legend='{{context}}',
          description='Included means the selected memory block was present in the request. '
                      'This does not prove that the model relied on it.')
    panel('Recalled paths matched by successful actions · last hour',
          'round(sum by(status) (increase(popot_memory_action_matches_total[1h])))', legend=STATUS_LEGEND,
          description='One observation per included passage. Unknown means no unique new path matched a successful '
                      'file read or check. A match does not establish that the passage caused success.')
    def average(total, observations):
        return rate(total) + ' / (' + rate(observations) + POSITIVE_SUFFIX

    panel('Included passages matched to actions', ratio('action_matches_total', 'status!="unknown"'),
          'percentunit', 'Matched', 'Unique paths in successful reads and fresh checks. This is a proxy for use.')
    panel('Checks reused · last hour', 'round(sum(increase(popot_memory_reused_checks_total[1h])))',
          legend='Reused', description='Cached results returned without running the command again.')
    panel('Automatic checkout corrections', average('corrections_total', 'correction_attempts_total'),
          'percentunit', 'Accepted', 'Corrected reads or check requests accepted by the tool. A test can still fail.')
    panel('Resumed turns completed', average('resumes_completed_total', 'resumes_total'),
          'percentunit', 'Completed', 'Includes continuations after waiting for delegated work.')
    panel('Time to first successful action after resume', average('resume_action_seconds_total', 'resume_actions_total'),
          's', 'Average', 'From worker turn start through the first successful file read, write, shell or fresh check.')
    panel('Reported cost per priced turn', average('cost_usd_total', 'priced_turns_total'), 'currencyUSD',
          'Average', 'Includes only turns with at least one provider cost observation. Partial usage may undercount.')
    for item in panels[inventory_start:]:
        item['options'] = {'legend': {'displayMode': 'table', 'placement': 'bottom', 'calcs': ['lastNotNull']},
                           'tooltip': {'mode': 'multi', 'sort': 'desc'}}
    # Keep existing panel links stable and put the inventory first.
    panels = panels[inventory_start:] + panels[:inventory_start]
    for index, item in enumerate(panels):
        item['gridPos'] = {'x': index % 2 * 12, 'y': index // 2 * 8, 'w': 12, 'h': 8}
    return {'uid': 'popot-memory', 'title': 'Agent Memory Quality', 'schemaVersion': 39,
            'description': 'Terminal AX turns with automatic recall snapshots. Inclusion does not establish use. Empty ratios have no samples.',
            'time': {'from': 'now-6h', 'to': 'now'}, 'refresh': '30s', 'panels': panels}
