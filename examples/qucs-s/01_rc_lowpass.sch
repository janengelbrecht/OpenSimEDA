<Qucs Schematic 25.1.2>
<Properties>
  <View=0,0,1600,1000,1,0,0>
  <Grid=10,10,1>
</Properties>
<Symbol>
</Symbol>
<Components>
  <S4Q_V V1 1 40 90 20 -26 0 1 "DC 0 AC 1" 1 "" 0 "" 0 "" 0 "" 0>
  <R R1 1 70 20 20 -26 0 0 "1 k" 1 "26.85" 0 "0.0" 0 "0.0" 0 "26.85" 0 "european" 0>
  <C C1 1 180 50 20 -26 0 3 "159.155 n" 1 "" 0 "neutral" 0>
  <GND * 1 40 140 20 -26 0 0>
  <GND * 1 180 100 20 -26 0 0>
  <.AC AC1 1 0 250 20 -26 0 0 "log" 1 "10" 1 "100000" 1 "201" 1 "no" 0>
  <INCLSCR INCLSCR1 1 0 350 20 -26 0 0 "\n.meas ac corner WHEN vdb(out)=-3.0103" 1 "" 0 "" 0>
</Components>
<Wires>
  <40 120 40 140 "" 0 0 0 "">
  <180 80 180 100 "" 0 0 0 "">
  <40 20 40 60 "" 0 0 0 "">
  <100 20 180 20 "" 0 0 0 "">
  <40 20 40 20 "in" 50 -10 0 "">
  <180 20 180 20 "out" 190 -10 0 "">
</Wires>
<Diagrams>
</Diagrams>
<Paintings>
  <Text 0 220 12 #000000 0 "RC low-pass filter: the corner is at 1/(2 pi R C) = 1 kHz">
</Paintings>
