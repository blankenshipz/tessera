import { Fragment } from 'react';
import { useStore } from '../../core/store';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { Screen } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { records } from './model';
import { StudyView } from './StudyView';
import { INSPECTIONS, PAGE, RANKINGS } from './terms';

/** Each view is read by its own button and keeps its own answer. */
export function TradingInspectScreen() {
  const { trading } = useApp(); const rankings = useStore(trading.surfaces.tournamentRankings);
  return (
    <Screen>
      <Text variant="muted">Each view loads by itself, so a refusal of one does not affect the others. The first read of a study can take several seconds.</Text>
      {INSPECTIONS.map((item, index) => (
        <Fragment key={item.name}>
          {item.group !== INSPECTIONS[index - 1]?.group ? <Text variant="title">{item.group}</Text> : null}
          <Card>
            <Tag value={item.evidence} /><Text variant="heading">{item.label}</Text><Text variant="muted">{item.text}</Text>
            <Button title={`Load ${item.label}`} onPress={() => trading[item.name]()} />
            <StudyView store={trading.surfaces[item.name]} label={item.label} go={offset => trading[item.name](PAGE, offset)}>
              {item.name === 'tournamentSeasons' ? data => <Actions>
                {records(data.items).map(({ season_id: season }) => (typeof season === 'string'
                  ? <Button key={season} title={`Show rankings: ${season}`} onPress={() => trading.tournamentRankings(season)} /> : null))}
              </Actions> : undefined}
            </StudyView>
          </Card>
        </Fragment>
      ))}
      <Card>
        <Tag value={RANKINGS.evidence} /><Text variant="heading">{RANKINGS.label}</Text><Text variant="muted">{RANKINGS.text}</Text>
        {rankings.value ? <Text>{`Season ${rankings.value.of}`}</Text> : <Text variant="muted">Load Paper seasons, then choose a season.</Text>}
        <StudyView store={trading.surfaces.tournamentRankings} label={RANKINGS.label} go={(offset, season) => trading.tournamentRankings(season, PAGE, offset)} />
      </Card>
    </Screen>
  );
}
