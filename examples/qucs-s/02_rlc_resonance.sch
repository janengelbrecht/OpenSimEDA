<Qucs Schematic 25.1.2>
<Properties>
  <View=0,0,1600,1000,1,0,0>
  <Grid=10,10,1>
</Properties>
<Symbol>
</Symbol>
<Components>
  <S4Q_V V1 1 40 90 20 -26 0 1 "DC 0 AC 1" 1 "" 0 "" 0 "" 0 "" 0>
  <L L1 1 70 20 20 -26 0 0 "1 m" 1 "" 0>
  <C C1 1 130 -60 20 -26 0 0 "1 u" 1 "" 0 "neutral" 0>
  <R R1 1 200 -30 20 -26 0 3 "10" 1 "26.85" 0 "0.0" 0 "0.0" 0 "26.85" 0 "european" 0>
  <GND * 1 40 140 20 -26 0 0>
  <GND * 1 200 20 20 -26 0 0>
  <.AC AC1 1 0 250 20 -26 0 0 "log" 1 "500" 1 "50000" 1 "401" 1 "no" 0>
  <INCLSCR INCLSCR1 1 0 350 20 -26 0 0 "\n.meas ac peak MAX vm(out)\n.meas ac resonance WHEN vp(out)=0" 1 "" 0 "" 0>
</Components>
<Wires>
  <40 120 40 140 "" 0 0 0 "">
  <200 0 200 20 "" 0 0 0 "">
  <40 20 40 60 "" 0 0 0 "">
  <160 -60 200 -60 "" 0 0 0 "">
  <100 -60 100 20 "" 0 0 0 "">
  <40 20 40 20 "in" 50 -10 0 "">
  <100 -60 100 -60 "mid" 110 -90 0 "">
  <200 -60 200 -60 "out" 210 -90 0 "">
</Wires>
<Diagrams>
</Diagrams>
<Paintings>
  <Text 0 220 12 #000000 0 "Series resonance at 1/(2 pi sqrt(L C)) = 5.03 kHz, where all of the voltage is across R">
</Paintings>
