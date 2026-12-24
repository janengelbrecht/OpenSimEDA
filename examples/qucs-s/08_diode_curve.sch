<Qucs Schematic 25.1.2>
<Properties>
  <View=0,0,1600,1000,1,0,0>
  <Grid=10,10,1>
</Properties>
<Symbol>
</Symbol>
<Components>
  <S4Q_V V1 1 40 90 20 -26 0 1 "DC 0" 1 "" 0 "" 0 "" 0 "" 0>
  <Sub D1 1 140 90 20 -26 0 0 "08_diode_curve_D1.sch" 0>
  <GND * 1 40 140 20 -26 0 0>
  <GND * 1 140 140 20 -26 0 0>
  <.DC DC1 1 0 250 20 -26 0 0 "26.85" 0 "0.001" 0 "1 pA" 0 "1 uV" 0 "no" 0 "150" 0 "no" 0 "none" 0 "CroutLU" 0>
  <.SW SW1 1 0 350 20 -26 0 0 "DC1" 1 "lin" 1 "V1" 1 "0.4" 1 "0.8" 1 "41" 1>
  <INCLSCR INCLSCR1 1 0 450 20 -26 0 0 "\n.model DX D(IS=1e-14)\n.meas dc current FIND I(V1) AT=0.7" 1 "" 0 "" 0>
</Components>
<Wires>
  <40 120 40 140 "" 0 0 0 "">
  <140 120 140 140 "" 0 0 0 "">
  <40 60 140 60 "" 0 0 0 "">
  <140 60 140 60 "a" 150 30 0 "">
</Wires>
<Diagrams>
</Diagrams>
<Paintings>
  <Text 0 220 12 #000000 0 "The current through a diode grows by a factor of ten for each 60 mV">
</Paintings>
